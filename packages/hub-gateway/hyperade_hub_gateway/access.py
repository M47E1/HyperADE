"""Optional Cloudflare Access JWT verification without external crypto packages."""

import base64
import hashlib
import hmac
import re
import time
from threading import Event, Lock
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from hyperade_protocol import decode_json

_LIMIT = 128 << 10
_SHA256_DER = bytes.fromhex("3031300d060960864801650304020105000420")


def _b64(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Invalid base64url")
    data = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii") != value:
        raise ValueError("Noncanonical base64url")
    return data


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch(url):
    request = Request(url, headers={"Accept": "application/json"})
    with build_opener(_NoRedirect()).open(request, timeout=3) as response:
        return decode_json(response.read(_LIMIT + 1), max_bytes=_LIMIT)


def _rsa(key, message, signature):
    n, e = key
    size = (n.bit_length() + 7) // 8
    sig = int.from_bytes(signature, "big")
    if len(signature) != size or sig >= n:
        return False
    digest = _SHA256_DER + hashlib.sha256(message).digest()
    expected = b"\x00\x01" + b"\xff" * (size - len(digest) - 3) + b"\x00" + digest
    return hmac.compare_digest(pow(sig, e, n).to_bytes(size, "big"), expected)


class AccessVerifier:
    def __init__(self, *, enabled=False, issuer="", aud="", owner_email="", fetcher=None,
                 clock=time.time, cache_ttl=300):
        self.enabled, self.issuer, self.aud, self.email = enabled, issuer, aud, owner_email
        self.fetch, self.clock, self.ttl = fetcher or _fetch, clock, max(1, min(3600, cache_ttl))
        self.keys, self.expiry, self.refresh, self.lock = {}, 0, float("-inf"), Lock()
        self.inflight = None
        if enabled:
            url = urlsplit(issuer)
            if (url.scheme != "https" or not url.hostname or url.username is not None
                    or url.path not in ("", "/") or url.query or url.fragment or not aud or not owner_email):
                raise ValueError("Expected an HTTPS issuer, audience and owner email")

    def _key(self, kid):
        with self.lock:
            now = self.clock()
            if now < self.expiry and kid in self.keys:
                return self.keys[kid]
            flight = self.inflight
            leader = flight is None and now >= self.refresh
            if leader:
                self.inflight = flight = Event()
                self.refresh = now + 5  # Throttle unknown kids even after a failed fetch.
        if leader:
            try:
                keys = self._fetch_keys()
                with self.lock:
                    self.keys, self.expiry = keys, self.clock() + self.ttl
            finally:
                with self.lock:
                    self.inflight = None
                    flight.set()
        elif flight is not None:
            flight.wait(3)
        with self.lock:
            return self.keys.get(kid) if self.clock() < self.expiry else None

    def _fetch_keys(self):
        keys = {}
        records = self.fetch(self.issuer.rstrip("/") + "/cdn-cgi/access/certs")["keys"]
        if not isinstance(records, list) or len(records) > 32:
            raise ValueError("Invalid JWKS")
        for row in records:
            if (row.get("kty") != "RSA" or row.get("alg", "RS256") != "RS256"
                    or row.get("use", "sig") != "sig"):
                continue
            name, n, e = row["kid"], row["n"], row["e"]
            if not isinstance(name, str) or not 1 <= len(name) <= 128 or name in keys:
                raise ValueError("Invalid or duplicate key ID")
            if not isinstance(n, str) or len(n) > 1366 or not isinstance(e, str) or len(e) > 6:
                continue
            n, e = (int.from_bytes(_b64(part), "big") for part in (n, e))
            if 2048 <= n.bit_length() <= 8192 and n % 2 and 3 <= e <= 0xffffffff and e % 2:
                keys[name] = n, e
        return keys

    def verify(self, token):
        if not self.enabled or not isinstance(token, str) or not 0 < len(token) <= 16384:
            return False
        try:
            head, claims, sig = token.split(".")
            header, payload = (decode_json(_b64(part)) for part in (head, claims))
            kid = header.get("kid")
            now = self.clock()
            exp, nbf, audience = payload.get("exp"), payload.get("nbf"), payload.get("aud")
            if (header.get("alg") != "RS256" or "crit" in header or "b64" in header
                    or not isinstance(kid, str) or not 1 <= len(kid) <= 128
                    or type(exp) is not int or type(nbf) is not int or not nbf <= now < exp
                    or payload.get("iss") != self.issuer or payload.get("email") != self.email
                    or not (audience == self.aud or isinstance(audience, list)
                            and all(isinstance(a, str) for a in audience) and self.aud in audience)):
                return False
            signature, key = _b64(sig), self._key(kid)
            return key is not None and _rsa(key, (head + "." + claims).encode("ascii"), signature)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return False
