"""RFC 8032 Ed25519, using extended Edwards coordinates over GF(2**255-19)."""

import base64
import binascii
import hashlib
import secrets
from functools import cache

_P = 2**255 - 19
L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, -1, _P) % _P
_I = pow(2, (_P - 1) // 4, _P)
_ID = (0, 1, 1, 0)


def _add(p, q):
    x, y, z, t = p
    u, v, w, s = q
    a = (y - x) * (v - u) % _P
    b = (y + x) * (v + u) % _P
    c = 2 * _D * t * s % _P
    d = 2 * z * w % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _mul(scalar, point):
    result = _ID
    while scalar:
        if scalar & 1:
            result = _add(result, point)
        point = _add(point, point)
        scalar >>= 1
    return result


def _equal(p, q):
    return (p[0] * q[2] - q[0] * p[2]) % _P == (p[1] * q[2] - q[1] * p[2]) % _P == 0


def _encode(p):
    x, y, z, _ = p
    inv = pow(z, -1, _P)
    return (y * inv % _P | ((x * inv % _P & 1) << 255)).to_bytes(32, "little")


def _decode(encoded):
    value = int.from_bytes(encoded, "little")
    y, parity = value & (2**255 - 1), value >> 255
    if y >= _P:
        raise ValueError("noncanonical Edwards point")
    yy = y * y % _P
    xx = (yy - 1) * pow(_D * yy + 1, -1, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if x * x % _P != xx:
        x = x * _I % _P
    if x * x % _P != xx or (x == 0 and parity):
        raise ValueError("invalid Edwards point")
    if x & 1 != parity:
        x = _P - x
    return x, y, 1, x * y % _P


_BASE = _decode((4 * pow(5, -1, _P) % _P).to_bytes(32, "little"))


def _bytes(value, size):
    return isinstance(value, bytes) and len(value) == size


def _public(pub):
    if not _bytes(pub, 32):
        raise ValueError("expected a 32-byte Ed25519 public key")
    point = _decode(pub)
    if _equal(point, _ID) or not _equal(_mul(L, point), _ID):
        raise ValueError("public key must be a nonidentity prime-order point")
    return point


def _expand(seed):
    digest = hashlib.sha512(seed).digest()
    scalar = (int.from_bytes(digest[:32], "little") & (2**254 - 8)) | 2**254
    return scalar, digest[32:]


def _hash_scalar(data):
    return int.from_bytes(hashlib.sha512(data).digest(), "little") % L


@cache
def _fast(backend):
    if backend == "pure-python":
        return None
    if backend not in ("cryptography", "auto"):
        raise ValueError("unknown Ed25519 backend")
    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519
    except ImportError:
        if backend == "auto":
            return None
        raise
    return ed25519


def backend_name(backend="auto") -> str:
    return "cryptography" if _fast(backend) else "pure-python"


def generate_keypair(*, backend="auto") -> tuple[bytes, bytes]:
    """Return (private seed, public key)."""
    seed = secrets.token_bytes(32)
    return seed, public_key_from_seed(seed, backend=backend)


def public_key_from_seed(seed: bytes, *, backend="auto") -> bytes:
    if not _bytes(seed, 32):
        raise ValueError("expected a 32-byte Ed25519 seed")
    fast = _fast(backend)
    if fast:
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        return fast.Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return _encode(_mul(_expand(seed)[0], _BASE))


def sign(seed: bytes, message: bytes, *, backend="auto") -> bytes:
    if not _bytes(seed, 32) or not isinstance(message, bytes):
        raise ValueError("expected a 32-byte seed and bytes message")
    fast = _fast(backend)
    if fast:
        return fast.Ed25519PrivateKey.from_private_bytes(seed).sign(message)
    scalar, prefix = _expand(seed)
    pub = _encode(_mul(scalar, _BASE))
    r = _hash_scalar(prefix + message)
    encoded_r = _encode(_mul(r, _BASE))
    s = (r + _hash_scalar(encoded_r + pub + message) * scalar) % L
    return encoded_r + s.to_bytes(32, "little")


def verify(public_key: bytes, message: bytes, signature: bytes, *, backend="auto") -> bool:
    if not _bytes(signature, 64) or not isinstance(message, bytes):
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= L:
        return False
    try:
        a = _public(public_key)
        r = _decode(signature[:32])
    except ValueError:
        return False
    fast = _fast(backend)
    if fast:
        from cryptography.exceptions import InvalidSignature
        if not _equal(_mul(L, r), _ID):
            return False
        try:
            fast.Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
        except InvalidSignature:
            return False
        return True
    h = _hash_scalar(signature[:32] + public_key + message)
    return _equal(_mul(s, _BASE), _add(r, _mul(h, a)))


def format_public_key(pub: bytes) -> str:
    _public(pub)
    return "ed25519:" + base64.b64encode(pub).decode("ascii")


def parse_public_key(text: str) -> bytes:
    if not isinstance(text, str) or len(text) != 52 or not text.startswith("ed25519:"):
        raise ValueError("invalid Ed25519 public key text")
    try:
        pub = base64.b64decode(text[8:], validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("invalid Ed25519 public key text") from None
    if format_public_key(pub) != text:
        raise ValueError("noncanonical Ed25519 public key text")
    return pub
