"""Optional Cloudflare Access JWT verification without external crypto packages."""

import base64
import hashlib
import hmac
import http.client
import re
import ssl
import time
from http.cookies import CookieError, SimpleCookie
from threading import Event, Lock, Thread
from urllib.error import HTTPError, URLError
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


def extract_access_jwt(header_value, cookie_header):
    if header_value is not None:
        return header_value
    try:
        morsel = SimpleCookie(cookie_header or "").get("CF_Authorization")
    except (CookieError, TypeError):
        return None
    return morsel.value if morsel is not None else None


def _transport_error(error):
    # urllib wraps handshake/certificate failures in URLError.reason.
    while isinstance(error, URLError) and not isinstance(error, HTTPError):
        reason = error.reason
        if not isinstance(reason, BaseException):
            return True
        error = reason
    return (not isinstance(error, (HTTPError, ssl.SSLError))
            and isinstance(error, (OSError, http.client.HTTPException)))


class AccessVerifier:
    def __init__(self, *, enabled=False, issuer="", aud="", owner_email="", fetcher=None,
                 clock=time.time, cache_ttl=300, grace_ttl=86400):
        self.enabled, self.issuer, self.aud, self.email = enabled, issuer, aud, owner_email
        self.fetch, self.clock, self.ttl = fetcher or _fetch, clock, max(1, min(3600, cache_ttl))
        self.keys, self.expiry, self.refresh, self.lock = {}, 0, float("-inf"), Lock()
        self.last_success, self.grace_ttl = None, grace_ttl
        self._transport_failure = self._hard_failure = False
        self._last_refresh_ok = False
        self.inflight = None
        if enabled:
            url = urlsplit(issuer)
            if (url.scheme != "https" or not url.hostname or url.username is not None
                    or url.path not in ("", "/") or url.query or url.fragment or not aud or not owner_email):
                raise ValueError("Expected an HTTPS issuer, audience and owner email")

    def prewarm(self):
        if self.enabled:
            Thread(target=self._refresh_keys, daemon=True).start()

    def _refresh_keys(self):
        with self.lock:
            now = self.clock()
            flight = self.inflight
            leader = flight is None and (now >= self.refresh or self._last_refresh_ok and now >= self.expiry)
            if leader:
                self.inflight = flight = Event()
                self.refresh = now + 5  # Throttle unknown kids even after a failed fetch.
                self._transport_failure = False
                self._last_refresh_ok = False
        if leader:
            try:
                keys = self._fetch_keys()
            except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError,
                    AttributeError, RecursionError) as exc:
                with self.lock:
                    self._transport_failure = _transport_error(exc)
                    self._hard_failure |= not self._transport_failure
            else:
                with self.lock:
                    self.keys, self.last_success = keys, self.clock()
                    self.expiry = self.last_success + self.ttl
                    self._transport_failure = self._hard_failure = False
                    self._last_refresh_ok = True
            finally:
                with self.lock:
                    self.inflight = None
                    flight.set()
        elif flight is not None:
            flight.wait(3)

    def _key(self, kid):
        with self.lock:
            if self.clock() < self.expiry and kid in self.keys:
                return self.keys[kid]
        self._refresh_keys()
        with self.lock:
            now = self.clock()
            if (now < self.expiry or (self._transport_failure and not self._hard_failure
                    and self.last_success is not None and 0 <= now - self.last_success <= self.grace_ttl)):
                return self.keys.get(kid)
            return None

    def _fetch_keys(self):
        keys = {}
        records = self.fetch(self.issuer.rstrip("/") + "/cdn-cgi/access/certs")["keys"]
        if not isinstance(records, list) or len(records) > 32:
            raise ValueError("Invalid JWKS")
        for row in records:
            if not isinstance(row, dict) or not isinstance(row.get("kty"), str):
                raise ValueError("Invalid JWKS key")
            if (row.get("kty") != "RSA" or row.get("alg", "RS256") != "RS256"
                    or row.get("use", "sig") != "sig"):
                continue
            name, n, e = row["kid"], row["n"], row["e"]
            if not isinstance(name, str) or not 1 <= len(name) <= 128 or name in keys:
                raise ValueError("Invalid or duplicate key ID")
            if not isinstance(n, str) or len(n) > 1366 or not isinstance(e, str) or len(e) > 6:
                raise ValueError("Invalid RSA key")
            n, e = (int.from_bytes(_b64(part), "big") for part in (n, e))
            if not (2048 <= n.bit_length() <= 8192 and n % 2 and 3 <= e <= 0xffffffff and e % 2):
                raise ValueError("Invalid RSA key")
            keys[name] = n, e
        return keys

    def verify(self, token):
        return self.verify_exp(token) is not None

    def verify_exp(self, token):
        if not self.enabled or not isinstance(token, str) or not 0 < len(token) <= 16384:
            return None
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
                return None
            signature, key = _b64(sig), self._key(kid)
            if (key is not None and _rsa(key, (head + "." + claims).encode("ascii"), signature)
                    and nbf <= self.clock() < exp):
                return exp
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            pass
        return None
