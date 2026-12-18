"""Hub backend for the API Connector demo module."""

from http.client import HTTPException
import json
import math
import re
import time
from urllib import error as urlerror, parse as urlparse, request as urlrequest

_MAX_REQ_BYTES = 64 << 10
_MAX_RESP_BYTES = 256 << 10
_DEFAULT_TIMEOUT = 8.0
_DEFAULT_PATH = "/health"
_DEFAULT_HEADER = "Authorization"
_DEFAULT_PREFIX = "Bearer "
_HEADER_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}$")
_FORBIDDEN_HEADERS = frozenset({
    "host", "connection", "keep-alive", "proxy-connection", "proxy-authenticate",
    "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade",
    "content-length", "content-type", "accept", "accept-encoding", "user-agent",
    "cookie", "origin", "referer", "forwarded", "x-forwarded-for",
    "x-forwarded-host", "x-forwarded-proto", "x-real-ip",
})
_ENCODED_TRAVERSAL_RE = re.compile(r"%(?:2e|2f|5c|00|0d|0a)", re.IGNORECASE)


class _NoRedirect(urlrequest.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _reject_constant(token):
    raise ValueError(f"Unsupported JSON constant: {token}")


def _validate_base_url(raw):
    if not isinstance(raw, str):
        return None
    url = raw.strip().rstrip("/")
    if not url or len(url) > 2048 or any(ord(c) <= 32 or ord(c) >= 127 or c == "\\" for c in url):
        return None
    try:
        parts = urlparse.urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or "@" in parts.netloc or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment or port == 0):
        return None
    return url, parts


def _format_host(parts):
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    default_port = 443 if parts.scheme == "https" else 80
    return f"{host}:{port}" if port is not None and port != default_port else host


def _validate_path(raw):
    if not isinstance(raw, str):
        return None
    path = raw.strip()
    if (not path or len(path) > 1024 or not path.startswith("/") or path.startswith("//")
            or "\\" in path or "#" in path
            or any(ord(c) <= 32 or ord(c) >= 127 for c in path)):
        return None
    path_only, _, _query = path.partition("?")
    if _ENCODED_TRAVERSAL_RE.search(path_only):
        return None
    for seg in path_only.split("/"):
        if seg in (".", ".."):
            return None
    decoded = urlparse.unquote(path_only)
    if "\\" in decoded or any(ord(c) < 32 or ord(c) == 127 for c in decoded):
        return None
    if any(seg in (".", "..") for seg in decoded.split("/")):
        return None
    return path


def _validate_auth(cfg):
    raw_key = cfg.get("api_key")
    if not isinstance(raw_key, str) or not raw_key:
        return None, None, ""
    if any(ord(c) < 32 or ord(c) == 127 for c in raw_key):
        return None, None, "invalid_api_key"
    header = cfg.get("auth_header", _DEFAULT_HEADER)
    if not isinstance(header, str):
        return None, None, "invalid_auth_header"
    header = header.strip()
    if not _HEADER_RE.fullmatch(header) or header.lower() in _FORBIDDEN_HEADERS:
        return None, None, "invalid_auth_header"
    prefix = cfg.get("auth_prefix", _DEFAULT_PREFIX)
    if not isinstance(prefix, str) or len(prefix) > 64 or any(ord(c) < 32 or ord(c) == 127 for c in prefix):
        return None, None, "invalid_auth_prefix"
    return header, f"{prefix}{raw_key}", ""


def _clamp_timeout(value):
    if type(value) in (int, float) and math.isfinite(value):
        return max(1.0, min(60.0, float(value)))
    return _DEFAULT_TIMEOUT


def _read_limited(stream, limit, deadline):
    buf = bytearray()
    truncated = False
    while True:
        if time.monotonic() > deadline:
            raise TimeoutError("upstream_timeout")
        chunk = stream.read(min(65536, limit + 1 - len(buf)))
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > limit:
            del buf[limit:]
            truncated = True
            break
    return bytes(buf), truncated


def _preview(raw, secret):
    text = raw.replace(b"\x00", b"").decode("utf-8", errors="replace")
    if secret:
        text = text.replace(secret, "[REDACTED]")
    return text


def register_hub(ctx):
    closed = False
    opener = urlrequest.build_opener(urlrequest.ProxyHandler({}), _NoRedirect())

    def on_close():
        nonlocal closed
        closed = True

    def info(_req):
        cfg = ctx.get_config() or {}
        valid = _validate_base_url(cfg.get("base_url"))
        default_path = _validate_path(cfg.get("default_path")) or _DEFAULT_PATH
        return {
            "configured": valid is not None,
            "base_url": _format_host(valid[1]) if valid else "",
            "default_path": default_path,
        }

    def proxy_request(req):
        if closed:
            return 503, {"error": "extension_closed"}
        raw = req.body or b""
        if len(raw) > _MAX_REQ_BYTES:
            return 413, {"error": "payload_too_large", "message": "Request body exceeds 64 KiB limit."}
        try:
            data = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            return 400, {"error": "invalid_request", "message": "Expected a JSON object."}
        if not isinstance(data, dict) or data.keys() - {"method", "path", "body"}:
            return 400, {"error": "invalid_request", "message": "Allowed fields: method, path, body."}
        method = data.get("method")
        if method not in ("GET", "POST"):
            return 400, {"error": "invalid_method", "message": "Method must be GET or POST."}
        path = _validate_path(data.get("path"))
        if path is None:
            return 400, {"error": "invalid_path", "message": "Path must start with '/' and stay relative to base_url."}
        has_body = "body" in data and data["body"] is not None
        if method == "GET" and has_body:
            return 400, {"error": "invalid_request", "message": "GET requests cannot include a body."}
        out_bytes = None
        if method == "POST" and has_body:
            try:
                out_bytes = json.dumps(data["body"], allow_nan=False, ensure_ascii=False).encode("utf-8")
            except (TypeError, ValueError, RecursionError):
                return 400, {"error": "invalid_body", "message": "Body must be valid JSON."}
            if len(out_bytes) > _MAX_REQ_BYTES:
                return 413, {"error": "payload_too_large", "message": "Encoded body exceeds 64 KiB limit."}
        cfg = ctx.get_config() or {}
        valid = _validate_base_url(cfg.get("base_url"))
        if valid is None:
            return 503, {"error": "base_url_not_configured", "message": "Configure base_url in extension settings."}
        base_url, parts = valid
        target = base_url + path
        target_parts = urlparse.urlsplit(target)
        if target_parts.scheme != parts.scheme or target_parts.netloc != parts.netloc:
            return 400, {"error": "invalid_path", "message": "Resolved path changed target host."}
        auth_header, auth_value, auth_err = _validate_auth(cfg)
        if auth_err:
            return 400, {"error": auth_err, "message": "Configured auth_header or auth_prefix is not allowed."}
        secret = cfg.get("api_key") if isinstance(cfg.get("api_key"), str) else ""
        headers = {
            "Accept": "application/json, text/plain;q=0.9, */*;q=0.5",
            "User-Agent": "HyperADE-API-Connector/0.1",
        }
        if out_bytes is not None:
            headers["Content-Type"] = "application/json"
        if auth_header is not None and auth_value is not None:
            headers[auth_header] = auth_value
        timeout = _clamp_timeout(cfg.get("timeout_sec"))
        upstream_req = urlrequest.Request(target, data=out_bytes, headers=headers, method=method)
        deadline = time.monotonic() + timeout
        try:
            with opener.open(upstream_req, timeout=timeout) as resp:
                ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                body_bytes, truncated = _read_limited(resp, _MAX_RESP_BYTES, deadline)
                status = resp.status
        except urlerror.HTTPError as exc:
            code = exc.code
            ctype = (exc.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower() if exc.headers else ""
            try:
                if 300 <= code < 400:
                    return 502, {
                        "error": "redirect_blocked",
                        "message": f"Upstream redirect (HTTP {code}) was rejected.",
                        "status": code,
                        "ok": False,
                        "content_type": "",
                        "body": "",
                    }
                body_bytes, truncated = _read_limited(exc, _MAX_RESP_BYTES, deadline)
            except (TimeoutError, OSError):
                body_bytes, truncated = b"", False
            finally:
                exc.close()
            text = _preview(body_bytes, secret)
            if truncated:
                text += "\n... [truncated at 256 KiB]"
            return 200, {"status": code, "ok": False, "content_type": ctype, "body": text}
        except TimeoutError:
            return 502, {"error": "upstream_timeout", "message": "Upstream API request timed out."}
        except (urlerror.URLError, HTTPException, OSError):
            return 502, {"error": "upstream_unreachable", "message": "Could not reach configured API endpoint."}
        text = _preview(body_bytes, secret)
        if truncated:
            text += "\n... [truncated at 256 KiB]"
        return 200, {"status": status, "ok": 200 <= status < 300, "content_type": ctype, "body": text}

    ctx.on_close(on_close)
    ctx.route("GET", "info", info)
    ctx.route("POST", "request", proxy_request)
