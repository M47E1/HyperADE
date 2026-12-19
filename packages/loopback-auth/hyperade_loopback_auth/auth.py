"""Loopback credentials and an authenticated HTTP/1.x connection probe."""

import hmac
import http.client
import ipaddress
import os
import re
import secrets

from .fs import _path, default_token_path, read_private, write_private

HEADER_TOKEN = "X-HyperADE-Token"
HEADER_NONCE = "X-HyperADE-Nonce"
HEADER_PROOF = "X-HyperADE-Proof"
ENV_TOKEN = "HYPERADE_LOOPBACK_TOKEN"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18089
_PROOF_PREFIX = "hyperade-health:"
_TOKEN = re.compile(r"[0-9a-fA-F]{64}")


def checked(token: str) -> str:
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise ValueError("expected a 64-hex ASCII token")
    return token


def accepts(expected: str, candidate: str) -> bool:
    return (isinstance(expected, str) and isinstance(candidate, str)
            and expected.isascii() and candidate.isascii()
            and hmac.compare_digest(expected, candidate))


def create(path=None, *, isolated=False) -> str:
    if isolated:
        if path is not None:
            raise ValueError("isolated tokens cannot be published")
        token = os.environ.get(ENV_TOKEN)
        return secrets.token_hex(32) if token is None else checked(token)
    path = _path(path)
    token = secrets.token_hex(32)
    write_private(path, token.encode("ascii"))
    return token


def current(path=None) -> str:
    return checked(read_private(_path(path)).decode("ascii"))


def proof(token: str, nonce: str, *, prefix: str = _PROOF_PREFIX) -> str:
    return hmac.digest(checked(token).encode("ascii"), (prefix + nonce).encode("ascii"), "sha256").hex()


def _fixed_body(response, limit, *, keep_alive=True):
    lengths = response.headers.get_all("Content-Length", [])
    closing = any(part.strip().lower() == "close"
                  for value in response.headers.get_all("Connection", []) for part in value.split(","))
    if (response.status != 200 or (keep_alive and (response.will_close or closing)) or response.chunked
            or response.headers.get_all("Transfer-Encoding") is not None
            or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0])
            or response.length != int(lengths[0]) or not 0 < response.length <= limit):
        raise ConnectionError("unexpected loopback response status or framing")
    size = response.length
    body = response.read(size)
    if len(body) != size or not response.isclosed():
        raise ConnectionError("incomplete loopback response")
    return body


def _pinned(conn, sock, fd):
    if sock is None or fd < 0 or conn.sock is not sock or sock.fileno() != fd:
        raise ConnectionError("loopback connection changed or closed")


def verify_peer(conn, token, *, host=f"{DEFAULT_HOST}:{DEFAULT_PORT}",
                health_path="/api/health", proof_prefix=_PROOF_PREFIX) -> bytes:
    nonce = secrets.token_hex(24)
    expected = proof(token, nonce, prefix=proof_prefix)
    conn.set_debuglevel(0)
    try:
        if conn.sock is None:
            conn.connect()
        conn.auto_open = 0  # Never reconnect after a successful proof.
        sock = conn.sock
        fd = sock.fileno() if sock is not None else -1
        _pinned(conn, sock, fd)
        address = ipaddress.ip_address(sock.getpeername()[0])
        if not address.is_loopback:
            raise ConnectionError("peer must use a loopback address")
        conn.request("GET", health_path, headers={"Host": host, HEADER_NONCE: nonce})
        with conn.getresponse() as response:
            values = response.headers.get_all(HEADER_PROOF, [])
            if len(values) != 1 or not accepts(expected, values[0]):
                raise ConnectionError("loopback peer proof failed")
            body = _fixed_body(response, 4096)
        _pinned(conn, sock, fd)
        return body
    except BaseException:
        conn.close()
        raise


def browser_ticket(path=None, *, host=DEFAULT_HOST, port=DEFAULT_PORT, timeout=2.0) -> str:
    token = current(path)
    authority = f"{host if ':' not in host else '[' + host + ']'}:{port}"
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        verify_peer(conn, token, host=authority)
        sock = conn.sock
        fd = sock.fileno()
        _pinned(conn, sock, fd)
        conn.request("POST", "/api/browser/ticket", headers={"Host": authority, HEADER_TOKEN: token})
        _pinned(conn, sock, fd)
        with conn.getresponse() as response:
            return checked(_fixed_body(response, 64, keep_alive=False).decode("ascii"))
    finally:
        conn.close()
