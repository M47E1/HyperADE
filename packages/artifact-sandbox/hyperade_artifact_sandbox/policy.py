"""Artifact type, path and HTTP response policy."""

import re
from urllib.parse import quote, unquote

HTML_CSP = (
    "sandbox allow-scripts; default-src 'none'; img-src data: blob:; "
    "style-src 'unsafe-inline' data:; script-src 'unsafe-inline' 'unsafe-eval' blob:; "
    "font-src data:; form-action 'none'; connect-src 'none'; frame-ancestors 'self'"
)
SVG_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'"

MAX_BYTES = {"img": 25 << 20, "html": 10 << 20, "file": 25 << 20}
TYPES = {
    "img": {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".webp": "image/webp", ".gif": "image/gif", ".svg": "image/svg+xml",
    },
    "html": {".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8"},
    "file": {
        ".pdf": "application/pdf", ".md": "text/markdown; charset=utf-8",
        ".txt": "text/plain; charset=utf-8", ".json": "application/json",
        ".csv": "text/csv; charset=utf-8", ".log": "text/plain; charset=utf-8",
    },
}

# Mirror git-ops without coupling the two standalone packages.
AGENT_DIRS = tuple(f".{agent}" for agent in ("codex", "claude"))
AGENT_PRIVATE = frozenset({
    *AGENT_DIRS, *(name + ".json" for name in AGENT_DIRS),
    "auth.json", ".credentials.json", "credentials.json", "oauth_creds.json",
})
_PRIVATE = AGENT_PRIVATE | {
    ".git", "node_modules", ".ssh", ".gnupg", ".scratch", ".hyperade-private", "receipts",
    ".env", "nodes.json", "ssh-nodes.json", "setup.json", "secrets.json", "stt.json",
    "automations-secrets.json", "bridge.json", "tracker.json", "channels.json",
}
_SECRETS = (".key", ".pem", ".token", ".pfx", ".db", ".db-wal", ".db-shm", ".lock")
_DEVICE = re.compile(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN\$|CONOUT\$", re.I)
_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f\ud800-\udfff]')
_ATTACHMENT = "attachment; filename*=UTF-8''"
_ENCODED = re.compile(r"(?:[A-Za-z0-9._~-]|%[A-F0-9]{2}){1,3072}")


def plain_segment(name):
    return (
        bool(name) and name == name.rstrip(" .") and not _INVALID.search(name)
        and not _DEVICE.fullmatch(name.split(".", 1)[0].rstrip(" "))
    )


def sensitive_segment(name):
    name = name.casefold()
    return (
        name in _PRIVATE
        or name.startswith((".env.", "state.db"))
        or ".sqlite" in name or name.endswith(_SECRETS)
    )


def attachment(name: str) -> str:
    if not plain_segment(name) or sensitive_segment(name):
        raise ValueError("Invalid download filename")
    return _ATTACHMENT + quote(name, safe="")


def _valid_disposition(kind, value, mime):
    if kind != "file":
        return value == "inline"
    if not value.startswith(_ATTACHMENT):
        return False
    encoded = value[len(_ATTACHMENT):]
    if not _ENCODED.fullmatch(encoded):
        return False
    try:
        name = unquote(encoded, errors="strict")
        suffix = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
        return attachment(name) == value and TYPES["file"].get(suffix) == mime
    except (ValueError, UnicodeError):
        return False


def _base_headers(mime, disposition):
    return {
        "Content-Type": mime,
        "Content-Disposition": disposition,
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
    }


def download_headers(name):
    """Local allowlisted downloads never use the HTML or image preview policy."""
    suffix = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return _base_headers(TYPES["file"].get(suffix, "application/octet-stream"), attachment(name))


def response_headers(kind, mime, disposition):
    if (
        kind not in TYPES or mime not in TYPES[kind].values()
        or not _valid_disposition(kind, disposition, mime)
    ):
        raise ValueError("Invalid artifact response")
    headers = _base_headers(mime, disposition)
    if kind == "html":
        headers.update({"Content-Security-Policy": HTML_CSP, "Referrer-Policy": "no-referrer"})
    elif mime == "image/svg+xml":
        headers["Content-Security-Policy"] = SVG_CSP
    return headers


def verify_proxy_headers(kind, header_pairs) -> bool:
    """Verify raw pairs before a framework can combine duplicate headers."""
    seen = {}
    security_fields = {"content-security-policy", "referrer-policy"}
    try:
        for key, value in header_pairs:
            key = key.lower()
            if key in seen or not re.fullmatch(r"[!#$%&'*+.^_a-z0-9|~-]+", key):
                return False
            if not isinstance(value, str) or re.search(r"[\x00-\x08\x0a-\x1f\x7f]", value):
                return False
            seen[key] = value
        expected = {
            key.lower(): value for key, value in response_headers(
                kind, seen["content-type"], seen["content-disposition"]
            ).items()
        }
        return all(seen.get(k) == v for k, v in expected.items()) and not (
            (security_fields - expected.keys()) & seen.keys()
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
