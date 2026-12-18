"""Hub backend for the Local RAG demo module."""

from http.client import HTTPException
import json
import math
import time
from urllib import error as urlerror, parse as urlparse, request as urlrequest

_MAX_REQ_BYTES = 16 << 10
_MAX_RESP_BYTES = 1 << 20
_MAX_TEXT_BUDGET = 28 << 10
_MAX_FIELD_BYTES = 512
_DEFAULT_TIMEOUT = 8.0
_DEFAULT_MAX_ITEMS = 8
_TITLE_KEYS = ("title", "name", "heading", "id")
_SOURCE_KEYS = ("source", "path", "file", "uri", "url")
_SNIPPET_KEYS = ("snippet", "text", "content", "chunk", "body")
_LIST_KEYS = ("items", "results", "documents", "data")


class _NoRedirect(urlrequest.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _reject_constant(token):
    raise ValueError(f"Unsupported JSON constant: {token}")


def _validate_url(raw):
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    if not url or len(url) > 2048 or any(ord(c) <= 32 or ord(c) >= 127 or c == "\\" for c in url):
        return None
    try:
        parts = urlparse.urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or "@" in parts.netloc or parts.username is not None or parts.password is not None
            or parts.fragment or port == 0):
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


def _clamp_timeout(value):
    if type(value) in (int, float) and math.isfinite(value):
        return max(1.0, min(60.0, float(value)))
    return _DEFAULT_TIMEOUT


def _clean_text(value, secret):
    text = value.replace("\x00", "").encode("utf-8", errors="replace").decode("utf-8")
    if secret:
        text = text.replace(secret, "[REDACTED]")
    return text.strip()


def _trunc_utf8(text, limit):
    if limit <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", errors="ignore")


def _first_str(entry, keys):
    for key in keys:
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _read_limited(stream, limit, deadline):
    buf = bytearray()
    while True:
        if time.monotonic() > deadline:
            raise TimeoutError("upstream_timeout")
        chunk = stream.read(min(65536, limit + 1 - len(buf)))
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
        if len(buf) > limit:
            raise ValueError("response_too_large")


def _parse_request(body):
    if len(body) > _MAX_REQ_BYTES:
        return None, (413, {"error": "payload_too_large", "message": "Request body exceeds 16 KiB."})
    try:
        data = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, (400, {"error": "invalid_request", "message": "Expected a JSON object."})
    if not isinstance(data, dict):
        return None, (400, {"error": "invalid_request", "message": "Expected a JSON object."})
    if data.keys() - {"query", "workspace_id", "max_items"}:
        return None, (400, {"error": "invalid_request", "message": "Unknown request field."})
    query = data.get("query")
    if not isinstance(query, str) or not query.strip():
        return None, (400, {"error": "invalid_request", "message": "Field 'query' must be a non-empty string."})
    payload = {"query": query.strip()}
    if "workspace_id" in data:
        ws = data["workspace_id"]
        if not isinstance(ws, str) or not ws.strip():
            return None, (400, {"error": "invalid_request", "message": "Field 'workspace_id' must be a non-empty string."})
        payload["workspace_id"] = ws.strip()
    max_items = data.get("max_items", _DEFAULT_MAX_ITEMS)
    if type(max_items) is not int or not 1 <= max_items <= 100:
        return None, (400, {"error": "invalid_request", "message": "Field 'max_items' must be an integer between 1 and 100."})
    payload["max_items"] = max_items
    return payload, None


def _normalize_items(doc, max_items, fallback_source, secret):
    rows = None
    if isinstance(doc, list):
        rows = doc
    elif isinstance(doc, dict):
        for key in _LIST_KEYS:
            if isinstance(doc.get(key), list):
                rows = doc[key]
                break
    if rows is None:
        return None
    items = []
    used = 0
    for idx, entry in enumerate(rows, 1):
        if len(items) >= max_items:
            break
        if not isinstance(entry, dict):
            continue
        title = _clean_text(_first_str(entry, _TITLE_KEYS) or f"Result {idx}", secret)
        source = _clean_text(_first_str(entry, _SOURCE_KEYS) or fallback_source, secret)
        raw_snippet = _clean_text(_first_str(entry, _SNIPPET_KEYS), secret)
        title = _trunc_utf8(title, _MAX_FIELD_BYTES) or f"Result {idx}"
        source = _trunc_utf8(source, _MAX_FIELD_BYTES)
        meta_bytes = len(title.encode("utf-8")) + len(source.encode("utf-8"))
        if used + meta_bytes > _MAX_TEXT_BUDGET:
            break
        remaining = _MAX_TEXT_BUDGET - used - meta_bytes
        snippet = _trunc_utf8(raw_snippet, remaining)
        if raw_snippet and not snippet:
            break
        used += meta_bytes + len(snippet.encode("utf-8"))
        items.append({"title": title, "source": source, "snippet": snippet})
    return items


def register_hub(ctx):
    closed = False
    opener = urlrequest.build_opener(urlrequest.ProxyHandler({}), _NoRedirect())

    def on_close():
        nonlocal closed
        closed = True

    def status(_req):
        cfg = ctx.get_config() or {}
        valid = _validate_url(cfg.get("endpoint_url"))
        return {"configured": valid is not None, "endpoint_host": _format_host(valid[1]) if valid else ""}

    def context(req):
        if closed:
            return 503, {"error": "extension_closed", "message": "Extension is shutting down."}
        payload, err = _parse_request(req.body or b"")
        if err is not None:
            return err
        cfg = ctx.get_config() or {}
        valid = _validate_url(cfg.get("endpoint_url"))
        if valid is None:
            return 503, {"error": "endpoint_not_configured", "message": "Configure endpoint_url in extension settings."}
        url, parts = valid
        host = _format_host(parts)
        raw_key = cfg.get("api_key")
        api_key = raw_key if isinstance(raw_key, str) and raw_key and not any(ord(c) < 32 or ord(c) == 127 for c in raw_key) else ""
        timeout = _clamp_timeout(cfg.get("timeout_sec"))
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "HyperADE-Local-RAG/0.1",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        out = json.dumps(payload, allow_nan=False, ensure_ascii=False).encode("utf-8")
        request = urlrequest.Request(url, data=out, headers=headers, method="POST")
        deadline = time.monotonic() + timeout
        try:
            with opener.open(request, timeout=timeout) as resp:
                raw = _read_limited(resp, _MAX_RESP_BYTES, deadline)
        except urlerror.HTTPError as exc:
            code = exc.code
            exc.close()
            if 300 <= code < 400:
                return 502, {"error": "redirect_blocked", "message": f"Upstream redirect (HTTP {code}) was rejected."}
            return 502, {"error": "upstream_http_error", "message": f"Upstream endpoint returned HTTP {code}."}
        except TimeoutError:
            return 502, {"error": "upstream_timeout", "message": "Upstream endpoint timed out."}
        except ValueError:
            return 502, {"error": "upstream_too_large", "message": "Upstream response exceeded 1 MiB limit."}
        except (urlerror.URLError, HTTPException, OSError):
            return 502, {"error": "upstream_unreachable", "message": "Could not reach configured RAG endpoint."}
        try:
            doc = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            return 502, {"error": "invalid_upstream_json", "message": "Upstream endpoint returned invalid JSON."}
        items = _normalize_items(doc, payload["max_items"], host, api_key)
        if items is None:
            return 502, {"error": "invalid_upstream_shape", "message": "Upstream JSON must contain an items/results list."}
        return {"items": items}

    ctx.on_close(on_close)
    ctx.route("GET", "status", status)
    ctx.route("POST", "context", context)
