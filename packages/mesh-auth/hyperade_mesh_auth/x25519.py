"""RFC 7748 X25519 Montgomery ladder (little-endian wire bytes)."""

import hmac

_P = 2**255 - 19
BASE_POINT = b"\x09" + bytes(31)


def _swap(bit, left, right):
    difference = -bit & (left ^ right)
    return left ^ difference, right ^ difference


def x25519(scalar: bytes, u_coordinate: bytes = BASE_POINT) -> bytes:
    if any(not isinstance(x, bytes) or len(x) != 32 for x in (scalar, u_coordinate)):
        raise ValueError("X25519 inputs must be 32-byte strings")
    k = (int.from_bytes(scalar, "little") & (2**254 - 8)) | 2**254
    x1 = (int.from_bytes(u_coordinate, "little") & (2**255 - 1)) % _P
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for shift in range(254, -1, -1):
        bit = (k >> shift) & 1
        x2, x3 = _swap(swap ^ bit, x2, x3)
        z2, z3 = _swap(swap ^ bit, z2, z3)
        swap = bit
        a, b = (x2 + z2) % _P, (x2 - z2) % _P
        aa, bb = a * a % _P, b * b % _P
        e = (aa - bb) % _P
        c, d = (x3 + z3) % _P, (x3 - z3) % _P
        da, cb = d * a % _P, c * b % _P
        x3 = (da + cb)**2 % _P
        z3 = x1 * (da - cb)**2 % _P
        x2 = aa * bb % _P
        z2 = e * (aa + 121665 * e) % _P
    x2, _ = _swap(swap, x2, x3)
    z2, _ = _swap(swap, z2, z3)
    return (x2 * pow(z2, _P - 2, _P) % _P).to_bytes(32, "little")


def shared_secret(private: bytes, peer_public: bytes) -> bytes:
    shared = x25519(private, peer_public)
    if hmac.compare_digest(shared, bytes(32)):
        raise ValueError("invalid X25519 peer share")
    return shared
