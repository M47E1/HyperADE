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
_UNSET = object()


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


def _hex_pat(byte):
    hi, lo = f"{byte:02x}"
    hp = f"[{hi}{hi.upper()}]" if hi.isalpha() else hi
    lp = f"[{lo}{lo.upper()}]" if lo.isalpha() else lo
    return f"%{hp}{lp}"


_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def _match_pct_bytes(text, pos, target):
    end = pos + 3 * len(target)
    if end > len(text):
        return False
    for idx, expected in enumerate(target):
        off = pos + 3 * idx
        if text[off] != "%" or text[off + 1] not in _HEX_CHARS or text[off + 2] not in _HEX_CHARS:
            return False
        if int(text[off + 1:off + 3], 16) != expected:
            return False
    return True


def _redact_pct_nfa(text, secret, *, plus_space, ignore_case=False):
    m = len(secret)
    if m == 0 or not text:
        return text
    lit_sets = []
    byte_sets = []
    for ch in secret:
        forms = {ch}
        if ignore_case:
            forms.add(ch.lower())
            forms.add(ch.upper())
        lits = {c for c in forms if len(c) == 1}
        if plus_space and ch == " ":
            lits.add("+")
        lit_sets.append(lits)
        byte_sets.append(tuple(sorted({c.encode("utf-8") for c in forms})))
    n = len(text)
    pending = {}
    spans = []
    for i in range(n):
        ch = text[i]
        cur = pending.pop(i, None)
        if ch in lit_sets[0] or (ch == "%" and any(_match_pct_bytes(text, i, b) for b in byte_sets[0])):
            if cur is None:
                cur = {0: i}
            elif 0 not in cur:
                cur[0] = i
        if not cur:
            continue
        for k, start in cur.items():
            adv = []
            if ch in lit_sets[k]:
                adv.append(i + 1)
            if ch == "%":
                for b in byte_sets[k]:
                    if _match_pct_bytes(text, i, b):
                        adv.append(i + 3 * len(b))
            nk = k + 1
            for nxt in adv:
                if nk == m:
                    spans.append((start, nxt))
                else:
                    bucket = pending.setdefault(nxt, {})
                    prev = bucket.get(nk)
                    if prev is None or start < prev:
                        bucket[nk] = start
    if not spans:
        return text
    spans.sort(key=lambda pair: (pair[0], -pair[1]))
    out = []
    last = 0
    for s, e in spans:
        if s >= last:
            out.append(text[last:s])
            out.append("[REDACTED]")
            last = e
        elif e > last:
            last = e
    out.append(text[last:])
    return "".join(out)


def _redact_pct_pass(text, secret_bytes, *, plus_space, ignore_case=False):
    buf = bytearray()
    starts = []
    ends = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "%" and i + 2 < n and text[i + 1] in _HEX_CHARS and text[i + 2] in _HEX_CHARS:
            buf.append(int(text[i + 1:i + 3], 16))
            starts.append(i)
            ends.append(i + 3)
            i += 3
        elif plus_space and ch == "+":
            buf.append(0x20)
            starts.append(i)
            ends.append(i + 1)
            i += 1
        else:
            enc = ch.encode("utf-8")
            buf.extend(enc)
            for _ in enc:
                starts.append(i)
                ends.append(i + 1)
            i += 1
    hay = bytes(buf)
    if ignore_case:
        if secret_bytes.decode("utf-8", errors="replace").lower() in hay.decode("utf-8", errors="replace").lower():
            return "[REDACTED]"
        return text
    m = len(secret_bytes)
    pos = hay.find(secret_bytes)
    if pos < 0:
        return text
    out = []
    last = 0
    while pos >= 0:
        s = starts[pos]
        e = ends[pos + m - 1]
        if s >= last:
            out.append(text[last:s])
            out.append("[REDACTED]")
            last = e
        pos = hay.find(secret_bytes, pos + m)
    out.append(text[last:])
    return "".join(out)


def _redact_plain(text, secret, *, ignore_case=False):
    if not secret or not text:
        return text
    variants = {
        secret,
        json.dumps(secret, ensure_ascii=True)[1:-1],
        json.dumps(secret, ensure_ascii=False)[1:-1],
        urlparse.quote(secret, safe=""),
        urlparse.quote_plus(secret),
        secret.replace("/", "\\/"),
    }
    for variant in sorted((v for v in variants if v), key=len, reverse=True):
        text = text.replace(variant, "[REDACTED]")
    if "%" in text or (" " in secret and "+" in text):
        if len(secret) <= 256 and ("%" in secret or ignore_case):
            text = _redact_pct_nfa(text, secret, plus_space=" " in secret, ignore_case=ignore_case)
        else:
            secret_bytes = secret.encode("utf-8")
            if "%" in text:
                text = _redact_pct_pass(text, secret_bytes, plus_space=False, ignore_case=ignore_case)
            if " " in secret and "+" in text:
                text = _redact_pct_pass(text, secret_bytes, plus_space=True, ignore_case=ignore_case)
    return text


def _decode_json_escapes(text):
    def _sub(match):
        tok = match.group(0)
        if tok.startswith("\\u"):
            return chr(int(tok[2:], 16))
        return _JSON_ESC_MAP[tok]

    return _JSON_ESC_RE.sub(_sub, text).encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _redact_text(text, secret, *, ignore_case=False):
    if not secret or not text:
        return text
    out = _redact_plain(text, secret, ignore_case=ignore_case)
    if "\\" in out:
        decoded = _decode_json_escapes(out)
        if ignore_case:
            decoded_cmp = decoded.lower()
            if decoded_cmp != out:
                redacted = _redact_plain(decoded_cmp, secret, ignore_case=True)
                if redacted != decoded_cmp:
                    out = redacted
        elif decoded != out:
            redacted = _redact_plain(decoded, secret)
            if redacted != decoded:
                out = redacted
    return out


def _redact_json_value(value, secret):
    def _clean_str(item):
        safe = item.encode("utf-8", errors="replace").decode("utf-8")
        return _redact_text(safe, secret) if secret else safe

    def _check_scalar(item):
        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError("non_finite_json_number")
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
    lower = raw.lower()
    if secret:
        lower = _redact_text(lower, secret, ignore_case=True)
        lo_secret = secret.lower()
        if lo_secret != secret:
            lower = _redact_text(lower, lo_secret, ignore_case=True)
    return lower[:256]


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
            formatted = _redact_plain(formatted, secret)
            return _trunc_utf8(formatted, _MAX_RESP_BYTES)
    redacted = _redact_text(text, secret)
    clipped, clipped_trunc = _trunc_utf8(redacted, _MAX_RESP_BYTES)
    return clipped, was_truncated or clipped_trunc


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
        if auth_header is not None and auth_value is not None:
            headers[auth_header] = auth_value
        timeout = _clamp_timeout(cfg.get("timeout_sec"))
        upstream_req = urlrequest.Request(target, data=out_bytes, headers=headers, method=method)
        deadline = time.monotonic() + timeout
        try:
            with opener.open(upstream_req, timeout=timeout) as resp:
                ctype = _clean_content_type(resp.headers.get("Content-Type"), secret)
                body_bytes, truncated = _read_limited(resp, _MAX_RESP_BYTES, deadline)
                status = resp.status
        except urlerror.HTTPError as exc:
            code = exc.code
            ctype = _clean_content_type(exc.headers.get("Content-Type"), secret) if exc.headers else ""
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
            text, truncated = _preview(body_bytes, secret, truncated)
            if truncated:
                text += "\n... [truncated at 256 KiB]"
            return 200, {"status": code, "ok": False, "content_type": ctype, "body": text}
        except TimeoutError:
            return 502, {"error": "upstream_timeout", "message": "Upstream API request timed out."}
        except (urlerror.URLError, HTTPException, OSError):
            return 502, {"error": "upstream_unreachable", "message": "Could not reach configured API endpoint."}
        text, truncated = _preview(body_bytes, secret, truncated)
        if truncated:
            text += "\n... [truncated at 256 KiB]"
        return 200, {"status": status, "ok": 200 <= status < 300, "content_type": ctype, "body": text}

    ctx.on_close(on_close)
    ctx.route("GET", "info", info)
    ctx.route("POST", "request", proxy_request)
