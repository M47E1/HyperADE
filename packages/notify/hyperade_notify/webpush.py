"""Optional Web Push: RFC 8291 single-record encryption and RFC 8292 VAPID."""

import base64
import json
import re
import secrets
import time
from functools import cache
from types import SimpleNamespace

from .channels import ChannelRequest, _url, push_transport, resolve_push_endpoint


class CryptoUnavailableError(RuntimeError):
    """The optional P-256 / AES-GCM backend is not installed."""


@cache
def _crypto():
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, utils
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    except (ImportError, OSError):
        raise CryptoUnavailableError("optional_crypto_required") from None
    return SimpleNamespace(ec=ec, hashes=hashes, serialization=serialization, utils=utils, AESGCM=AESGCM, HKDF=HKDF)


def is_available() -> bool:
    try:
        _crypto()
    except CryptoUnavailableError:
        return False
    return True


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _decode(text, size):
    if not isinstance(text, str) or len(text) != (size * 8 + 5) // 6 or not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise ValueError("Invalid push key")
    data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if len(data) != size or _b64(data) != text:
        raise ValueError("Invalid push key")
    return data


def _public_bytes(key):
    formats = _crypto().serialization
    return key.public_key().public_bytes(formats.Encoding.X962, formats.PublicFormat.UncompressedPoint)


def generate_vapid_key() -> bytes:
    crypto = _crypto()
    formats = crypto.serialization
    key = crypto.ec.generate_private_key(crypto.ec.SECP256R1())
    return key.private_bytes(formats.Encoding.PEM, formats.PrivateFormat.PKCS8, formats.NoEncryption())


def _private(pem):
    crypto = _crypto()
    key = crypto.serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, crypto.ec.EllipticCurvePrivateKey) or not isinstance(key.curve, crypto.ec.SECP256R1):
        raise ValueError("Expected P-256 VAPID key")
    return key


def vapid_public_key(pem) -> str:
    return _b64(_public_bytes(_private(pem)))


def _receiver(ua_public):
    ec = _crypto().ec
    if len(ua_public) != 65 or ua_public[0] != 4:
        raise ValueError("Expected uncompressed P-256 key")
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)


def validate_subscription(payload):
    _crypto()
    keys = payload.get("keys") if isinstance(payload, dict) else None
    if (not isinstance(keys, dict) or keys.keys() != {"p256dh", "auth"} or "endpoint" not in payload
            or payload.keys() - {"endpoint", "keys", "expirationTime"}):
        raise ValueError("Invalid push subscription")
    _receiver(_decode(keys["p256dh"], 65))
    _decode(keys["auth"], 16)
    resolve_push_endpoint(payload["endpoint"])
    return payload["endpoint"], keys["p256dh"], keys["auth"]


def vapid_authorization(endpoint, pem, *, now=None):
    crypto = _crypto()
    key = _private(pem)
    parts = _url(endpoint, False)
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    port = f":{parts.port}" if parts.port not in (None, 443) else ""
    claims = {"aud": "https://" + host + port, "exp": int(time.time() if now is None else now) + 43200,
              "sub": "mailto:noreply@localhost.invalid"}
    header = _b64(b'{"typ":"JWT","alg":"ES256"}')
    token = header + "." + _b64(json.dumps(claims, separators=(",", ":")).encode())
    der = key.sign(token.encode("ascii"), crypto.ec.ECDSA(crypto.hashes.SHA256()))
    r, s = crypto.utils.decode_dss_signature(der)
    signature = _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={token}.{signature}, k={_b64(_public_bytes(key))}"


def _derive(shared, auth, salt, ua_public, as_public):
    crypto = _crypto()

    def derive(secret, salt, info, length):
        return crypto.HKDF(algorithm=crypto.hashes.SHA256(), length=length, salt=salt, info=info).derive(secret)

    ikm = derive(shared, auth, b"WebPush: info\x00" + ua_public + as_public, 32)
    cek = derive(ikm, salt, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = derive(ikm, salt, b"Content-Encoding: nonce\x00", 12)
    return ikm, cek, nonce


def _encrypt(plaintext, ua_public, auth, *, salt, as_private_key):
    """Deterministic core for RFC 8291 Appendix A. Never use the signing key for ECDH."""
    crypto = _crypto()
    if (len(auth) != 16 or len(salt) != 16 or len(plaintext) > 3993
            or not isinstance(as_private_key.curve, crypto.ec.SECP256R1)):
        raise ValueError("Invalid push record")
    as_public = _public_bytes(as_private_key)
    shared = as_private_key.exchange(crypto.ec.ECDH(), _receiver(ua_public))
    _, cek, nonce = _derive(shared, auth, salt, ua_public, as_public)
    header = salt + (4096).to_bytes(4, "big") + bytes([len(as_public)]) + as_public
    return header + crypto.AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)


def encrypt(plaintext, p256dh, auth):
    ec = _crypto().ec
    return _encrypt(plaintext, _decode(p256dh, 65), _decode(auth, 16), salt=secrets.token_bytes(16),
                    as_private_key=ec.generate_private_key(ec.SECP256R1()))


# Never take a URL, path or query from an event. Use a small, canonical navigation grammar.
_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_THREAD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}")
_SENSITIVE = re.compile(
    r"[/\\%]|ticket|token|authorization|cookie|password|passwd|passphrase|secret|key|bearer|session[_-]?id"
    r"|(?:auth|pwd|credential)\s*[:=]"
    r"|\b(?:sk-|gh[pousr]_|eyJ)[\w-]+|[0-9a-f]{32}|[a-z0-9_+-]{48}", re.I)


def deep_link(message):
    node, adapter, thread = message.node_id, message.adapter_id, message.thread_id
    if (message.event_type == "turn.approval_required" or not _ID.fullmatch(node)
            or not _ID.fullmatch(adapter) or not _THREAD.fullmatch(thread)
            or any(_SENSITIVE.search(value) for value in (node, adapter, thread))):
        return "#inbox"
    return f"#commander?node={node}&adapter={adapter}&thread={thread}"


def notification(message):
    def safe(text, limit):
        if _SENSITIVE.search(text):
            return ""
        return " ".join("".join(c if c.isprintable() else " " for c in text).split())[:limit]

    return {"title": safe(message.title, 100) or "HyperADE", "body": safe(message.body, 240),
            "url": deep_link(message)}


def send(subscription, pem, message, *, timeout=10.0):
    _crypto()
    endpoint = subscription["endpoint"]
    headers = {"Authorization": vapid_authorization(endpoint, pem), "TTL": "300",
               "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream"}
    payload = json.dumps(notification(message), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    body = encrypt(payload, subscription["p256dh"], subscription["auth"])
    return push_transport(ChannelRequest(endpoint, body, headers), timeout=timeout)
