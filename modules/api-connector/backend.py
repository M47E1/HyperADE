"""Hub backend for the API Connector demo module."""

from array import array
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
_HEADER_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}\Z")
_FORBIDDEN_HEADERS = frozenset({
    "host", "connection", "keep-alive", "proxy-connection", "proxy-authenticate",
    "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade",
    "content-length", "content-type", "content-encoding", "content-language",
    "content-location", "content-md5", "content-range", "content-disposition",
    "accept", "accept-charset", "accept-encoding", "accept-language",
    "user-agent", "cookie", "set-cookie", "origin", "referer", "referrer",
    "forwarded", "via", "x-real-ip", "x-original-url", "x-rewrite-url",
    "true-client-ip", "cf-connecting-ip", "cf-access-jwt-assertion",
    "cf-access-authenticated-user-email", "date", "expect", "from",
    "max-forwards", "range", "if-match", "if-none-match", "if-modified-since",
    "if-unmodified-since", "if-range", "upgrade-insecure-requests",
})
_FORBIDDEN_HEADER_PREFIXES = ("x-forwarded-", "x-hyperade-", "proxy-", "sec-")
_PCT_INVALID_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_ENCODED_BAD_RE = re.compile(r"%(?:25|2e|2f|5c|00|0d|0a)", re.IGNORECASE)
_JSON_ESC_RE = re.compile(r'\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt])')
_JSON_ESC_MAP = {
    '\\"': '"', "\\\\": "\\", "\\/": "/", "\\b": "\b",
    "\\f": "\f", "\\n": "\n", "\\r": "\r", "\\t": "\t",
}


def _has_ctrl(value):
    return any(ord(c) <= 0x1F or 0x7F <= ord(c) <= 0x9F for c in value)


class _NoRedirect(urlrequest.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _reject_constant(token):
    raise ValueError(f"Unsupported JSON constant: {token}")


def _validate_base_url(raw):
    if not isinstance(raw, str):
        return None
    url = raw.strip().rstrip("/")
    if not url or len(url) > 2048 or "?" in url or "#" in url or any(ord(c) <= 32 or ord(c) >= 127 or c == "\\" for c in url):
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
    if not isinstance(raw, str) or not raw or raw != raw.strip() or _has_ctrl(raw):
        return None
    if (len(raw) > 1024 or not raw.startswith("/") or raw.startswith("//")
            or "\\" in raw or "#" in raw
            or any(ord(c) <= 32 or ord(c) >= 127 for c in raw)):
        return None
    if _PCT_INVALID_RE.search(raw) or _ENCODED_BAD_RE.search(raw):
        return None
    path_only, _, query = raw.partition("?")
    if any(seg in (".", "..") for seg in path_only.split("/")):
        return None
    try:
        decoded_path = urlparse.unquote(path_only, errors="strict")
        decoded_query = urlparse.unquote(query, errors="strict") if query else ""
    except UnicodeDecodeError:
        return None
    if ("\\" in decoded_path or "#" in decoded_path or decoded_path.startswith("//")
            or _has_ctrl(decoded_path)
            or any(seg in (".", "..") for seg in decoded_path.split("/"))):
        return None
    if "\\" in decoded_query or _has_ctrl(decoded_query):
        return None
    return raw


def _validate_auth(cfg):
    raw_key = cfg.get("api_key")
    if raw_key is None or raw_key == "":
        return None, None, ""
    if (not isinstance(raw_key, str) or raw_key != raw_key.strip()
            or _has_ctrl(raw_key) or any(ord(c) > 0xFF for c in raw_key)):
        return None, None, "invalid_api_key"
    header = cfg.get("auth_header", _DEFAULT_HEADER)
    if not isinstance(header, str) or not header or header != header.strip() or _has_ctrl(header):
        return None, None, "invalid_auth_header"
    lower = header.lower()
    if (not _HEADER_RE.fullmatch(header)
            or lower in _FORBIDDEN_HEADERS
            or lower.startswith(_FORBIDDEN_HEADER_PREFIXES)):
        return None, None, "invalid_auth_header"
    prefix = cfg.get("auth_prefix", _DEFAULT_PREFIX)
    if not isinstance(prefix, str) or len(prefix) > 64:
        return None, None, "invalid_auth_prefix"
    if prefix:
        prefix_core = prefix[:-1] if prefix.endswith(" ") else prefix
        if (not prefix_core or prefix[0].isspace() or prefix_core != prefix_core.strip()
                or _has_ctrl(prefix) or any(ord(c) > 0xFF or (c.isspace() and c != " ") for c in prefix)):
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


# Keep auth headers and target URLs out of diagnostics. For upstream echoes,
# match literals and one URL-encoding layer, not ambiguous mixed/nested escapes.
_URL_BYTE = re.compile(rb"%[0-9a-fA-F]{2}|.", re.DOTALL)


def _split_secret(text, secret, ignore_case):
    variants = {
        secret,
        urlparse.quote(secret),
        urlparse.quote(secret, safe=""),
        urlparse.quote_plus(secret),
        json.dumps(secret, ensure_ascii=True)[1:-1],
        json.dumps(secret, ensure_ascii=False)[1:-1],
        secret.replace("/", "\\/"),
    }
    if ignore_case:
        variants = {v.lower() for v in variants}
        secret = secret.lower()
    # Insert markers only after scanning; short keys can occur in "[REDACTED]".
    parts = [text]
    for variant in sorted(variants, key=lambda v: (-len(v), v)):
        if variant in text:
            parts = [piece for part in parts for piece in part.split(variant)]
    if "%" in text or (" " in secret and "+" in text):
        parts = [piece for part in parts for piece in _split_url(part, secret, ignore_case)]
    return parts


def _split_url(text, secret, ignore_case):
    # Compare decoded bytes, but splice only matched spans from the original.
    if len(text) < len(secret):
        return [text]
    raw = text.encode("utf-8")
    view = urlparse.unquote_to_bytes(raw.replace(b"+", b" ") if " " in secret else raw)
    needle = secret.encode("utf-8")
    if ignore_case:
        view = view.lower()
    if needle not in view:
        return [text]
    offsets = array("I", (m.start() for m in _URL_BYTE.finditer(raw)))
    offsets.append(len(raw))
    parts = []
    pos = 0
    for part in view.split(needle):
        end = pos + len(part)
        parts.append(raw[offsets[pos]:offsets[end]].decode("utf-8"))
        pos = end + len(needle)
    return parts


def _decode_json_escapes(text):
    def _sub(match):
        tok = match.group(0)
        if tok.startswith("\\u"):
            return chr(int(tok[2:], 16))
        return _JSON_ESC_MAP[tok]

    return _JSON_ESC_RE.sub(_sub, text).encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _redact_text(text, secret, *, ignore_case=False):
    if not isinstance(secret, str) or not secret or len(text) < len(secret):
        return text
    parts = _split_secret(text, secret, ignore_case)
    for i, part in enumerate(parts):
        if "\\" not in part or len(part) < len(secret):
            continue
        decoded = _decode_json_escapes(part)
        if ignore_case:
            decoded = decoded.lower()
        if decoded != part:
            pieces = _split_secret(decoded, secret, ignore_case)
            if len(pieces) > 1:
                parts[i] = "[REDACTED]".join(pieces)
    return "[REDACTED]".join(parts)


def _redact_json_value(value, secret):
    def _clean_str(item):
        safe = item.encode("utf-8", errors="replace").decode("utf-8")
        return _redact_text(safe, secret) if secret else safe

    def _check_scalar(item):
        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError("non_finite_json_number")
        # Mask scalar echoes here, never the JSON syntax or already masked strings.
        if secret:
            literal = json.dumps(item)
            if secret in literal:
                return literal.replace(secret, "[REDACTED]")
        return item

    if isinstance(value, str):
        return _clean_str(value)
    if not isinstance(value, (dict, list)):
        return _check_scalar(value)
    root = {} if isinstance(value, dict) else []
    stack = [(value, root)]
    while stack:
        src, dst = stack.pop()
        if isinstance(src, dict):
            for k, v in src.items():
                nk = _clean_str(k) if isinstance(k, str) else k
                if isinstance(v, str):
                    dst[nk] = _clean_str(v)
                elif isinstance(v, dict):
                    child = {}
                    dst[nk] = child
                    stack.append((v, child))
                elif isinstance(v, list):
                    child = []
                    dst[nk] = child
                    stack.append((v, child))
                else:
                    dst[nk] = _check_scalar(v)
        else:
            for v in src:
                if isinstance(v, str):
                    dst.append(_clean_str(v))
                elif isinstance(v, dict):
                    child = {}
                    dst.append(child)
                    stack.append((v, child))
                elif isinstance(v, list):
                    child = []
                    dst.append(child)
                    stack.append((v, child))
                else:
                    dst.append(_check_scalar(v))
    return root


def _trunc_utf8(text, limit):
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= limit:
        return encoded.decode("utf-8"), False
    return encoded[:limit].decode("utf-8", errors="ignore"), True


def _clean_content_type(raw_header, secret):
    raw = (raw_header or "").split(";", 1)[0].strip()
    raw = "".join(c for c in raw if ord(c) >= 0x20 and not (0x7F <= ord(c) <= 0x9F))
    return _redact_text(raw.lower(), secret, ignore_case=True)[:256]


def _preview(raw, secret, was_truncated):
    text = raw.replace(b"\x00", b"").decode("utf-8", errors="replace")
    if not was_truncated:
        try:
            parsed = json.loads(text, parse_constant=_reject_constant)
            cleaned = _redact_json_value(parsed, secret)
            formatted = json.dumps(cleaned, ensure_ascii=False, indent=2, allow_nan=False)
        except (ValueError, RecursionError):
            pass
        else:
            return _trunc_utf8(formatted, _MAX_RESP_BYTES)
    redacted = _redact_text(text, secret)
    clipped, clipped_trunc = _trunc_utf8(redacted, _MAX_RESP_BYTES)
    return clipped, was_truncated or clipped_trunc


def _default_paths(cfg):
    path = _validate_path(cfg.get("default_path")) or _DEFAULT_PATH
    prefill = _redact_text(path, cfg.get("api_key"))
    # The UI submits the prefill as a path. Masking can consume "/" or exceed the length limit.
    return path, _validate_path("/" + prefill.lstrip("/")) or "/[REDACTED]"


def register_hub(ctx):
    closed = False
    opener = urlrequest.build_opener(urlrequest.ProxyHandler({}), _NoRedirect())

    def on_close():
        nonlocal closed
        closed = True

    def info(_req):
        cfg = ctx.get_config() or {}
        valid = _validate_base_url(cfg.get("base_url"))
        secret = cfg.get("api_key")
        _, prefill = _default_paths(cfg)
        return {
            "configured": valid is not None,
            "base_url": _redact_text(_format_host(valid[1]), secret) if valid else "",
            "default_path": prefill,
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
        # Resolve only the exact current prefill, never expand markers in edited paths.
        if "[REDACTED]" in path:
            default_path, prefill = _default_paths(cfg)
            if path == prefill:
                path = default_path
        target = base_url + path
        target_parts = urlparse.urlsplit(target)
        if target_parts.scheme != parts.scheme or target_parts.netloc != parts.netloc or target_parts.fragment or "#" in target:
            return 400, {"error": "invalid_path", "message": "Resolved path changed target host."}
        auth_header, auth_value, auth_err = _validate_auth(cfg)
        if auth_err:
            return 400, {"error": auth_err, "message": "Configured auth_header, auth_prefix, or api_key is not allowed."}
        secret = cfg.get("api_key") if isinstance(cfg.get("api_key"), str) else ""
        headers = {
            "Accept": "application/json, text/plain;q=0.9, */*;q=0.5",
            "User-Agent": "HyperADE-API-Connector/0.1",
        }
        if out_bytes is not None:
            headers["Content-Type"] = "application/json"
        timeout = _clamp_timeout(cfg.get("timeout_sec"))
        deadline = time.monotonic() + timeout
        try:
            upstream_req = urlrequest.Request(target, data=out_bytes, headers=headers, method=method)
            if auth_header is not None:
                upstream_req.add_unredirected_header(auth_header, auth_value)
            with opener.open(upstream_req, timeout=timeout) as resp:
                ctype = _clean_content_type(resp.headers.get("Content-Type"), secret)
                body_bytes, truncated = _read_limited(resp, _MAX_RESP_BYTES, deadline)
                status = resp.status
        except urlerror.HTTPError as exc:
            status = exc.code
            try:
                if 300 <= status < 400:
                    return 502, {
                        "error": "redirect_blocked",
                        "message": f"Upstream redirect (HTTP {status}) was rejected.",
                        "status": status,
                        "ok": False,
                        "content_type": "",
                        "body": "",
                    }
                ctype = _clean_content_type(exc.headers.get("Content-Type"), secret) if exc.headers else ""
                body_bytes, truncated = _read_limited(exc, _MAX_RESP_BYTES, deadline)
            except (HTTPException, OSError):
                body_bytes, truncated = b"", False
            finally:
                exc.close()
        except TimeoutError:
            return 502, {"error": "upstream_timeout", "message": "Upstream API request timed out."}
        except (urlerror.URLError, HTTPException, OSError, ValueError):
            return 502, {"error": "upstream_unreachable", "message": "Could not reach configured API endpoint."}
        text, truncated = _preview(body_bytes, secret, truncated)
        if truncated:
            text += "\n... [truncated at 256 KiB]"
        return 200, {"status": status, "ok": 200 <= status < 300, "content_type": ctype, "body": text}

    ctx.on_close(on_close)
    ctx.route("GET", "info", info)
    ctx.route("POST", "request", proxy_request)
