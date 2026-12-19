"""Standalone standard-library mesh authentication."""

from . import aead
from .ed25519 import backend_name, format_public_key, generate_keypair, parse_public_key, public_key_from_seed, sign, verify
from .pairing import (
    TAILNET_CIDRS, PairingChallenge, PairingCodeManager, is_private_lan_network, node_pairing_cidrs,
    validate_pairing_cidrs, validate_pairing_peer,
)
from .session import (
    DEFAULT_TTL_SECONDS, HEADER_MAC, HEADER_SESSION_ID, ClientHandshake, ClientHello,
    ClientHelloV2, ServerHello, ServerHelloV2, Session, SessionAcceptor, SessionMacVerifier, SessionStore,
    StreamExhausted, hkdf_sha256, sign_session_request,
)
from .signing import (
    HEADER_NODE_ID, HEADER_NONCE, HEADER_SIGNATURE, HEADER_TARGET_NODE, HEADER_TIMESTAMP,
    MeshVerifier, VerifyResult, is_allowed_ip, sign_request,
)

__all__ = [
    "aead", "ClientHelloV2", "ServerHelloV2", "StreamExhausted",
    "DEFAULT_TTL_SECONDS", "HEADER_MAC", "HEADER_NODE_ID", "HEADER_NONCE", "HEADER_SESSION_ID",
    "HEADER_SIGNATURE", "HEADER_TARGET_NODE", "HEADER_TIMESTAMP", "ClientHandshake", "ClientHello", "MeshVerifier",
    "PairingChallenge", "PairingCodeManager", "ServerHello", "Session", "SessionAcceptor", "TAILNET_CIDRS",
    "SessionMacVerifier", "SessionStore", "VerifyResult", "backend_name", "format_public_key",
    "generate_keypair", "hkdf_sha256", "is_allowed_ip", "is_private_lan_network", "node_pairing_cidrs",
    "parse_public_key", "public_key_from_seed", "sign", "sign_request", "sign_session_request",
    "validate_pairing_cidrs", "validate_pairing_peer", "verify",
]
