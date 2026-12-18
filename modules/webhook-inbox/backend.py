"""Hub backend for the Webhook Inbox demo module (HMAC-SHA256 verified)."""

from collections import deque
from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import re
import secrets
import threading

_MAX_BODY_BYTES = 64 << 10
_MAX_PREVIEW_BYTES = 2 << 10
_MAX_REQ_BYTES = 16 << 10
_RING_CAP = 100
_SIG_RE = re.compile(r"^sha256=([0-9a-fA-F]{64})\Z")
_SIG_HEADERS = ("x-hub-signature-256", "x-webhook-signature-256")
_JSON_ESC_RE = re.compile(r'\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt])')
_JSON_ESC_MAP = {
    '\\"': '"', "\\\\": "\\", "\\/": "/", "\\b": "\b",
    "\\f": "\f", "\\n": "\n", "\\r": "\r", "\\t": "\t",
}


def _reject_constant(token):
    raise ValueError(f"Unsupported JSON constant: {token}")


def _clamp_max_events(value):
    if type(value) in (int, float) and math.isfinite(value):
        return max(1, min(_RING_CAP, int(value)))
    return _RING_CAP


def _redact_secret(text, secret):
    if not secret or not text:
        return text
    variants = {
        secret,
        json.dumps(secret, ensure_ascii=True)[1:-1],
        json.dumps(secret, ensure_ascii=False)[1:-1],
        secret.replace("/", "\\/"),
    }
    for variant in sorted((v for v in variants if v), key=len, reverse=True):
        text = text.replace(variant, "[REDACTED]")
    return text


def _decode_json_escapes(text):
    def _sub(match):
        tok = match.group(0)
        if tok.startswith("\\u"):
            return chr(int(tok[2:], 16))
        return _JSON_ESC_MAP[tok]

    return _JSON_ESC_RE.sub(_sub, text).encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _redact_raw_text(text, secret):
    if not secret or not text:
        return text
    out = _redact_secret(text, secret)
    if "\\" in out:
        decoded = _decode_json_escapes(out)
        if decoded != out:
            redacted = _redact_secret(decoded, secret)
            if redacted != decoded:
                out = redacted
    return out


def _redact_json_value(value, secret):
    def _clean_str(item):
        safe = item.replace("\x00", "").encode("utf-8", errors="replace").decode("utf-8")
        return _redact_raw_text(safe, secret) if secret else safe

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


def _clean_text(value, limit, secret):
    if not isinstance(value, str):
        return ""
    text = value.replace("\x00", "").encode("utf-8", errors="replace").decode("utf-8")
    text = _redact_raw_text(text, secret)
    return " ".join(text.split())[:limit]


def _trunc_utf8(text, limit, secret):
    cleaned = text.replace("\x00", "").encode("utf-8", errors="replace").decode("utf-8")
    cleaned = _redact_raw_text(cleaned, secret)
    raw = cleaned.encode("utf-8")
    if len(raw) <= limit:
        return cleaned
    return raw[:limit].decode("utf-8", errors="ignore")


def _verify_signature(headers, raw_body, secret):
    if not isinstance(headers, Mapping):
        return False
    found = {}
    for key, value in headers.items():
        if not isinstance(key, str):
            continue
        lk = key.lower()
        if lk in _SIG_HEADERS:
            if lk in found:
                return False
            found[lk] = value
    present = [found[name] for name in _SIG_HEADERS if name in found]
    if not present:
        return False
    digests = []
    for supplied in present:
        if (not isinstance(supplied, str) or not supplied or supplied != supplied.strip()
                or any(ord(c) <= 0x1F or 0x7F <= ord(c) <= 0x9F for c in supplied)):
            return False
        match = _SIG_RE.fullmatch(supplied)
        if match is None:
            return False
        digests.append(match.group(1).lower())
    if len(digests) == 2 and not hmac.compare_digest(digests[0], digests[1]):
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(digests[0], expected)


def _summarize(headers, raw_body, secret):
    event = headers.get("x-github-event") or headers.get("x-webhook-event") or ""
    source = headers.get("x-webhook-source") or ""
    has_json = False
    doc = None
    formatted = ""
    if raw_body:
        try:
            parsed = json.loads(raw_body.decode("utf-8"), parse_constant=_reject_constant)
            doc = _redact_json_value(parsed, secret)
            formatted = json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False)
        except (UnicodeDecodeError, ValueError, RecursionError):
            has_json = False
        else:
            has_json = True
    if has_json and isinstance(doc, dict):
        if not event:
            for key in ("event", "type", "topic"):
                if isinstance(doc.get(key), str) and doc[key].strip():
                    event = doc[key]
                    break
        if not source:
            if isinstance(doc.get("source"), str) and doc["source"].strip():
                source = doc["source"]
            elif isinstance(doc.get("repository"), dict) and isinstance(doc["repository"].get("full_name"), str):
                source = doc["repository"]["full_name"]
            elif isinstance(doc.get("sender"), dict) and isinstance(doc["sender"].get("login"), str):
                source = doc["sender"]["login"]
        summary = ""
        for key in ("summary", "message", "title", "action", "status"):
            if isinstance(doc.get(key), str) and doc[key].strip():
                summary = doc[key]
                break
        if not summary:
            keys = [str(k) for k in list(doc.keys())[:6]]
            summary = f"JSON keys: {', '.join(keys)}" if keys else "Empty JSON object"
        preview = _trunc_utf8(formatted, _MAX_PREVIEW_BYTES, secret)
    elif has_json:
        safe_formatted = _redact_raw_text(formatted, secret)
        summary = " ".join(safe_formatted.split())[:160] or "(empty body)"
        preview = _trunc_utf8(safe_formatted, _MAX_PREVIEW_BYTES, secret)
    else:
        text = raw_body.decode("utf-8", errors="replace").replace("\x00", "")
        text = _redact_raw_text(text, secret)
        summary = " ".join(text.split())[:160] or "(empty body)"
        preview = _trunc_utf8(text, _MAX_PREVIEW_BYTES, secret)
    return (
        _clean_text(event, 80, secret) or "webhook",
        _clean_text(source, 80, secret) or "inbound",
        _clean_text(summary, 200, secret) or "(empty body)",
        preview,
    )


def register_hub(ctx):
    lock = threading.Lock()
    ring = deque(maxlen=_RING_CAP)
    closed = False

    def _get_secret():
        cfg = ctx.get_config() or {}
        secret = cfg.get("signing_secret")
        if isinstance(secret, str) and secret:
            return secret, cfg
        return "", cfg

    def _unread_locked():
        return sum(1 for item in ring if not item["read"])

    def on_close():
        nonlocal closed
        with lock:
            closed = True
            ring.clear()

    def badge(_req):
        with lock:
            count = _unread_locked()
        return {"unread": count, "count": count}

    def list_events(_req):
        secret, _ = _get_secret()
        with lock:
            rows = [dict(item) for item in reversed(ring)]
            count = _unread_locked()
        return {"configured": bool(secret), "unread": count, "events": rows}

    def ingest(req):
        with lock:
            if closed:
                return 503, {"error": "extension_closed"}
        secret, cfg = _get_secret()
        if not secret:
            return 503, {
                "error": "webhook_secret_not_configured",
                "message": "Configure signing_secret in extension settings before accepting webhooks.",
            }
        raw = bytes(req.body) if isinstance(req.body, (bytes, bytearray)) else b""
        if len(raw) > _MAX_BODY_BYTES:
            return 413, {"error": "payload_too_large", "message": "Webhook body exceeds 64 KiB limit."}
        if not _verify_signature(req.headers, raw, secret):
            return 401, {"error": "invalid_signature", "message": "Missing or invalid HMAC-SHA256 signature."}
        event, source, summary, preview = _summarize(req.headers, raw, secret)
        entry = {
            "id": secrets.token_hex(12),
            "received_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "event": event,
            "source": source,
            "summary": summary,
            "payload_preview": preview,
            "read": False,
        }
        cap = _clamp_max_events(cfg.get("max_events"))
        with lock:
            if closed:
                return 503, {"error": "extension_closed"}
            ring.append(entry)
            while len(ring) > cap:
                ring.popleft()
        return 202, {"accepted": True, "id": entry["id"]}

    def mark_read(req):
        raw = req.body or b""
        if len(raw) > _MAX_REQ_BYTES:
            return 413, {"error": "payload_too_large"}
        try:
            data = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            return 400, {"error": "invalid_request"}
        if not isinstance(data, dict) or data.keys() - {"id", "all"}:
            return 400, {"error": "invalid_request"}
        mark_all = data.get("all") is True
        target_id = data.get("id")
        if not mark_all and (not isinstance(target_id, str) or not target_id.strip()):
            return 400, {"error": "invalid_request"}
        with lock:
            for item in ring:
                if mark_all or item["id"] == target_id:
                    item["read"] = True
            count = _unread_locked()
        return {"unread": count, "count": count}

    def clear(_req):
        with lock:
            ring.clear()
        return {"unread": 0, "count": 0}

    ctx.on_close(on_close)
    ctx.route("GET", "badge", badge)
    ctx.route("GET", "events", list_events)
    ctx.route("POST", "ingest", ingest)
    ctx.route("POST", "read", mark_read)
    ctx.route("POST", "clear", clear)
