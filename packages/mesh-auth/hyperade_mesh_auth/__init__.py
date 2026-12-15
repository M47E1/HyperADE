"""Standalone standard-library mesh authentication."""

from .ed25519 import backend_name, format_public_key, generate_keypair, parse_public_key, public_key_from_seed, sign, verify
from .pairing import PairingChallenge, PairingCodeManager
from .session import (
    DEFAULT_TTL_SECONDS, HEADER_MAC, HEADER_SESSION_ID, ClientHandshake, ClientHello,
    ServerHello, Session, SessionAcceptor, SessionMacVerifier, SessionStore, hkdf_sha256, sign_session_request,
)
from .signing import (
    HEADER_NODE_ID, HEADER_NONCE, HEADER_SIGNATURE, HEADER_TARGET_NODE, HEADER_TIMESTAMP,
    MeshVerifier, VerifyResult, is_allowed_ip, sign_request,
)

__all__ = [
    "DEFAULT_TTL_SECONDS", "HEADER_MAC", "HEADER_NODE_ID", "HEADER_NONCE", "HEADER_SESSION_ID",
    "HEADER_SIGNATURE", "HEADER_TARGET_NODE", "HEADER_TIMESTAMP", "ClientHandshake", "ClientHello", "MeshVerifier",
    "PairingChallenge", "PairingCodeManager", "ServerHello", "Session", "SessionAcceptor",
    "SessionMacVerifier", "SessionStore", "VerifyResult", "backend_name", "format_public_key",
    "generate_keypair", "hkdf_sha256", "is_allowed_ip", "parse_public_key", "public_key_from_seed",
    "sign", "sign_request", "sign_session_request", "verify",
]
