"""Private composer preferences and owner-only, direct speech transcription."""

from functools import partial
import http.client
import ipaddress
from pathlib import Path
import re
import secrets
import socket
import ssl
from threading import RLock
from urllib.parse import urlsplit

from hyperade_adapter_base import AdapterError
from hyperade_loopback_auth.fs import private_directory, read_private, write_private
from hyperade_notify.channels import _url as validate_url
from hyperade_protocol import decode_json, encode_json

from .local import object_body
from .remote import reply

_AUDIO_LIMIT = 10 << 20
_REPLY_LIMIT = 256 << 10
_CONFIG_LIMIT = 64 << 10
_TEMPLATES_LIMIT = 1 << 20
_AUDIO = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "mp4", "audio/wav": "wav", "audio/mpeg": "mp3"}
_DEFAULT = dict(enabled=False, base_url="", api_key="", model="whisper-1", allow_loopback=False)
_BUILTINS = (
    ("review", "Code review", "Review the changes for bugs and regressions. Cite file paths and lines. Do not edit files."),
    ("explain", "Explain code", "Explain how this code works and trace its data flow. Do not edit files."),
    ("tests", "Test plan", "Identify missing test cases and propose a test plan. Do not run commands or edit files."),
    ("summarize", "Summarize", "Summarize the changes, risks and open questions. Do not edit files."),
)
_TEMPLATE_ID = r"[a-zA-Z0-9_-]{1,64}"
_DELETE = re.compile(r"/api/templates/(" + _TEMPLATE_ID + r")/delete")
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
# Also exclude transition/special ranges classified differently by older Python releases.
_SPECIAL = tuple(map(ipaddress.ip_network, ("192.0.0.0/24", "192.88.99.0/24", "2001::/23", "2002::/16", "3fff::/20")))


def _templates(rows):
    if not isinstance(rows, list) or len(rows) > 50:
        raise ValueError("Too many templates")
    ids, triggers = set(), set()
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != {"id", "trigger", "label", "body"}
                or not all(isinstance(value, str) for value in row.values())
                or not re.fullmatch(_TEMPLATE_ID, row["id"]) or row["id"] in ids
                or not re.fullmatch("[a-z0-9_-]{1,32}", row["trigger"]) or row["trigger"] in triggers
                or not row["label"].strip() or len(row["label"]) > 128 or not row["label"].isprintable()
                or not row["body"].strip() or len(row["body"].encode()) > 8192
                or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", row["body"])):
            raise ValueError("Invalid template")
        ids.add(row["id"])
        triggers.add(row["trigger"])
    return rows


def _allowed_ip(ip, host, allow_loopback):
    if host in _LOOPBACK:
        return allow_loopback and str(ip) in _LOOPBACK
    if (not ip.is_global or ip.is_private or ip.is_unspecified or ip.is_multicast
            or ip.is_reserved or ip.is_link_local or ip.is_loopback):
        return False
    if ip.version == 6 and (ip.ipv4_mapped or ip.is_site_local):
        return False
    return not any(ip in network for network in _SPECIAL)


def _endpoint(url, allow_loopback):
    # Reuse Notify's authority, IP-literal, control character and scheme checks.
    # Retain the original host for credential scoping, Host and TLS verification.
    parts = validate_url(url, allow_loopback)
    if parts.scheme == "http":
        parts = urlsplit(url)  # Notify rewrites plaintext localhost to an IPv4 literal.
    host = parts.hostname
    if ("?" in url or len(url) > 2048 or parts.scheme == "http" and host not in _LOOPBACK
            or host.rstrip(".") == "localhost" and (not allow_loopback or host != "localhost")):
        raise ValueError("Invalid transcription endpoint")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass  # DNS is checked at connection time, never trusted from a prior config save.
    else:
        if not _allowed_ip(ip, host, allow_loopback):
            raise ValueError("Invalid transcription address")
    return parts


def _origin(url):
    if not url:
        return None
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def _validate_config(cfg):
    if (not isinstance(cfg, dict) or cfg.keys() != _DEFAULT.keys()
            or type(cfg["enabled"]) is not bool or type(cfg["allow_loopback"]) is not bool
            or not isinstance(cfg["api_key"], str) or not re.fullmatch(r"[!-~]{0,4096}", cfg["api_key"])
            or not isinstance(cfg["model"], str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,200}", cfg["model"])
            or not isinstance(cfg["base_url"], str) or cfg["enabled"] and not cfg["base_url"]):
        raise ValueError("Invalid transcription preferences")
    if cfg["base_url"]:
        _endpoint(cfg["base_url"], cfg["allow_loopback"])
    return cfg


def _public(cfg):
    return {**{k: cfg[k] for k in ("enabled", "base_url", "model", "allow_loopback")},
            "has_api_key": bool(cfg["api_key"])}


class ComposerStore:
    def __init__(self, data):
        self.templates_path = Path(data) / "templates.json"
        self.config_path = Path(data) / ".hyperade-private" / "stt.json"
        # Private readers on Windows deny replacement until their handles close.
        self._lock = RLock()

    def templates(self, demo=False):
        if not demo:
            try:
                with self._lock:
                    self.templates_path.lstat()
                    raw = read_private(self.templates_path, max_bytes=_TEMPLATES_LIMIT)
            except FileNotFoundError:
                pass
            else:
                return _templates(decode_json(raw, max_bytes=_TEMPLATES_LIMIT))
        return [dict(id="builtin-" + key, trigger=key, label=label, body=body) for key, label, body in _BUILTINS]

    def edit(self, item=None, *, delete=None):
        with self._lock:
            rows = self.templates()
            if delete is not None:
                edited = [row for row in rows if row["id"] != delete]
                if len(edited) == len(rows):
                    raise AdapterError(404, "not_found", "Unknown template")
                result = {"ok": True}
            else:
                result = {"id": secrets.token_hex(12), **item}
                edited = [result if row["id"] == result["id"] else row for row in rows]
                if result not in edited:
                    edited.append(result)
            raw = encode_json(_templates(edited))
            if len(raw) > _TEMPLATES_LIMIT:
                raise ValueError("Template storage limit")
            write_private(self.templates_path, raw)
            return result

    def _config(self):
        try:
            with self._lock, private_directory(self.config_path.parent):
                raw = read_private(self.config_path, max_bytes=_CONFIG_LIMIT)
        except FileNotFoundError:
            return _DEFAULT.copy()
        return _validate_config(decode_json(raw, max_bytes=_CONFIG_LIMIT))

    def public_config(self, demo=False):
        return _public(_DEFAULT if demo else self._config())

    def configure(self, patch):
        with self._lock:
            old = self._config()
            cfg = old | patch
            supplied = patch.get("api_key", "")
            if supplied is None or supplied == "":
                cfg["api_key"] = ""
            _validate_config(cfg)
            if supplied == "" and _origin(old["base_url"]) == _origin(cfg["base_url"]):
                cfg["api_key"] = old["api_key"]
            with private_directory(self.config_path.parent, create=True):
                write_private(self.config_path, encode_json(cfg))
            return _public(cfg)

    def transcribe(self, audio, mime):
        cfg = self._config()
        if not cfg["enabled"]:
            raise AdapterError(409, "stt_disabled", "Transcription is disabled")
        try:
            return _forward(cfg, audio, mime)
        except (ValueError, OSError, http.client.HTTPException, OverflowError):
            raise AdapterError(502, "stt_failed", "Transcription failed") from None


def _connect(parts, allow_loopback):
    host = parts.hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not answers or any(not _allowed_ip(ipaddress.ip_address(addr[0]), host, allow_loopback)
                          for _, _, _, _, addr in answers):
        raise ValueError("Disallowed transcription address")
    # No proxy discovery or redirect handler. Pin the checked numeric address;
    # HTTPConnection must never reopen a socket by hostname, even after a close.
    conn = http.client.HTTPConnection(host, port, timeout=30)
    conn.auto_open = False
    for family, kind, proto, _, addr in answers:
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(30)
            sock.connect(addr)
            if parts.scheme == "https":
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
            conn.sock = sock
            return conn
        except ConnectionRefusedError:
            sock.close()
            if host != "localhost":  # A local service may listen on only one address family.
                raise
        except BaseException:
            sock.close()
            raise
    raise ConnectionRefusedError


def _forward(cfg, audio, mime):
    parts = _endpoint(cfg["base_url"], cfg["allow_loopback"])
    boundary = secrets.token_hex(24)
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n{cfg["model"]}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.{_AUDIO[mime]}"\r\n'
            f'Content-Type: {mime}\r\n\r\n').encode() + audio + f"\r\n--{boundary}--\r\n".encode()
    headers = {"Host": parts.netloc, "Content-Type": "multipart/form-data; boundary=" + boundary}
    if key := cfg["api_key"]:
        headers["Authorization"] = "Bearer " + key
    conn = _connect(parts, cfg["allow_loopback"])
    try:
        conn.request("POST", parts.path.rstrip("/") + "/audio/transcriptions", body, headers)
        with conn.getresponse() as response:
            if not 200 <= response.status < 300:
                raise ValueError("Rejected upstream response")
            result = decode_json(response.read(_REPLY_LIMIT + 1), max_bytes=_REPLY_LIMIT)
            if (not isinstance(result, dict) or not isinstance(result.get("text"), str)
                    or key and key in result["text"]):
                raise ValueError("Invalid transcription")
            return {"text": result["text"]}
    finally:
        conn.close()


def composer_route(path):
    return path == "/api/templates" or path.startswith(("/api/templates/", "/api/stt/"))


def handle_composer_route(handler, hub, method, path, url, owner, scoped, epoch):
    store = hub.composer
    if scoped is not None or not owner and (method != "GET" or path != "/api/templates"):
        raise AdapterError(403, "forbidden", "Local owner required")
    if url.query or path != url.path:
        raise ValueError("Unexpected composer parameters")
    if method == "GET" and path == "/api/templates":
        return reply({"templates": store.templates(hub.demo_mode)})
    if method == "GET" and path == "/api/stt/config":
        return reply(store.public_config(hub.demo_mode))
    if method != "POST":
        raise AdapterError(404, "not_found", "Unknown composer route")
    if hub.demo_mode:
        raise AdapterError(409, "disabled_in_demo", "Disabled in demo mode")

    if path == "/api/stt/transcribe":
        audio = handler._body(_AUDIO_LIMIT)
        mime = handler._one("Content-Type", "").partition(";")[0].strip().lower()
        if mime not in _AUDIO:
            raise AdapterError(415, "unsupported_media", "Expected recorded audio")
        if not audio:
            raise ValueError("Empty recording")
        operation = partial(store.transcribe, audio, mime)
    elif path in ("/api/templates", "/api/stt/config"):
        handler._require_json()
        arg = object_body(handler._body(_CONFIG_LIMIT))
        operation = partial(store.edit if path == "/api/templates" else store.configure, arg)
    elif match := _DELETE.fullmatch(path):
        if handler._length():
            raise ValueError("Unexpected body")
        operation = partial(store.edit, delete=match[1])
    else:
        raise AdapterError(404, "not_found", "Unknown composer route")

    with hub.write_scope(expected_epoch=epoch):
        return reply(operation())
