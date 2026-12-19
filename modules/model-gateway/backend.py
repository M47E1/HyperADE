"""Opt-in, single-hop HTTPS forwarding for a direct local Hub owner."""

from http.client import HTTPException, HTTPSConnection
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import stat
from tempfile import NamedTemporaryFile
from threading import Lock
from time import monotonic
from urllib import error, parse, request

_CONFIG_LIMIT = 64 << 10
_REQUEST_LIMIT = 1 << 20  # Hub DEFAULT_MAX_JSON_BYTES
_RESPONSE_LIMIT = 2 << 20
_DEFAULT_TIMEOUT_S = 30
_DEFAULTS = {"enabled": False, "active_channel": "", "channels": [], "revision": 0}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,159}")
# Supplement older Python ipaddress tables, including transition mechanisms
# and the cloud platform virtual IP which otherwise looks publicly routable.
_EXCLUDED = tuple(map(ipaddress.ip_network, (
    "168.63.129.16/32", "192.0.0.0/24", "192.88.99.0/24",
    "2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20",
)))
_V6_UNICAST = ipaddress.ip_network("2000::/3")


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _no_constant(_):
    raise ValueError


def _encode(value):
    return json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _object(raw):
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_no_constant)
    if not isinstance(value, dict):
        raise ValueError
    return value


def _public_ip(address):
    if (not address.is_global or address.is_multicast or address.is_reserved
            or address.is_loopback or address.is_link_local or address.is_unspecified
            or (address.version == 6 and (address not in _V6_UNICAST or address.scope_id))
            or any(address in net for net in _EXCLUDED)):
        raise ValueError
    return address


def _base_url(raw):
    """Canonical origin and unambiguous path prefix. Never resolve on config changes."""
    if not isinstance(raw, str) or len(raw) > 2048 or not re.fullmatch(r"[!-~]+", raw):
        raise ValueError
    parts = parse.urlsplit(raw)
    host = parts.hostname
    if (parts.scheme != "https" or not host or len(host) > 253
            or not re.fullmatch(r"(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?", parts.netloc)
            or parts.port == 0 or "?" in raw or "#" in raw
            or not re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)*/?", parts.path)
            or any(piece in (".", "..") for piece in parts.path.split("/"))):
        raise ValueError
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        if (len(labels) < 2 or not all(_LABEL.fullmatch(s) for s in labels)
                or re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)", labels[-1])
                or host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa", ".onion"))):
            raise ValueError
    else:
        _public_ip(ip)
        host = f"[{ip}]" if ip.version == 6 else str(ip)
    port = f":{parts.port}" if parts.port not in (None, 443) else ""
    return f"https://{host}{port}{parts.path.rstrip('/')}"


def _resolve(url):
    parts = parse.urlsplit(url)
    try:
        address = ipaddress.ip_address(parts.hostname)
    except ValueError:
        answers = socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM,
                                     proto=socket.IPPROTO_TCP)
        if not answers:
            raise ValueError
        checked = []
        for family, _, _, _, sockaddr in answers:
            ip = _public_ip(ipaddress.ip_address(sockaddr[0]))
            if family != (socket.AF_INET if ip.version == 4 else socket.AF_INET6) or (
                    ip.version == 6 and sockaddr[3]):
                raise ValueError
            checked.append(ip)
        return checked[0]
    return _public_ip(address)


class _PinnedConnection(HTTPSConnection):
    """Keep the authority for Host and certificate verification, not for dialing."""

    def __init__(self, host, *, timeout, context, address):
        super().__init__(host, timeout=timeout, context=context)
        self.address = address

    def connect(self):
        family = socket.AF_INET if self.address.version == 4 else socket.AF_INET6
        with socket.socket(family, socket.SOCK_STREAM) as tcp:
            tcp.settimeout(self.timeout)
            tcp.connect((str(self.address), self.port))
            if ipaddress.ip_address(tcp.getpeername()[0]) != self.address:
                raise ValueError
            self.sock = self._context.wrap_socket(tcp, server_hostname=self.host)


class _PinnedHTTPS(request.HTTPSHandler):
    def __init__(self, address):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        super().__init__(debuglevel=0, context=context)
        self.address = address

    def https_open(self, req):
        return self.do_open(_PinnedConnection, req, address=self.address, context=self._context)


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise error.HTTPError(req.full_url, code, "redirect blocked", headers, fp)


def _read_response(response, deadline):
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise ValueError
    size = response.headers.get("Content-Length")
    if size is not None and (not size.isdecimal() or int(size) > _RESPONSE_LIMIT):
        raise ValueError
    data = bytearray()
    while len(data) <= _RESPONSE_LIMIT:
        chunk = response.read1(min(65536, _RESPONSE_LIMIT + 1 - len(data)))
        if monotonic() > deadline:
            raise TimeoutError
        if not chunk:
            if size is not None and len(data) != int(size):
                raise ValueError
            return _object(data)
        data.extend(chunk)
    raise ValueError


def _send(channel, resource, payload):
    url = channel["base_url"] + "/" + resource
    timeout = _safe_timeout(channel.get("timeout_s"))
    deadline = monotonic() + timeout
    opener = request.build_opener(request.ProxyHandler({}), _NoRedirect(), _PinnedHTTPS(_resolve(url)))
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = request.Request(url, data=payload, headers=headers)
    req.add_unredirected_header("Authorization", "Bearer " + channel["api_key"])
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    with opener.open(req, timeout=remaining) as response:
        return _read_response(response, deadline)


def _timeout(value):
    if type(value) not in (int, float) or not 1 <= value <= 60:
        raise ValueError
    return value


def _safe_timeout(value, fallback=_DEFAULT_TIMEOUT_S):
    try:
        return _timeout(value)
    except ValueError:
        return fallback


def _channel(row, previous, timeout, *, strict_timeout=True):
    if not isinstance(row, dict) or row.keys() - {"id", "base_url", "api_key", "timeout_s", "model_map"}:
        raise ValueError
    name = row.get("id")
    if not isinstance(name, str) or not _ID.fullmatch(name):
        raise ValueError
    old = previous.get(name, {})
    url = _base_url(row.get("base_url", old.get("base_url")))
    aliases = row.get("model_map", old.get("model_map", {}))
    if (not isinstance(aliases, dict) or len(aliases) > 64
            or any(not isinstance(s, str) or not _MODEL.fullmatch(s) for pair in aliases.items() for s in pair)):
        raise ValueError
    key = row.get("api_key", "")
    if key is None:
        key = ""
    elif old and (key == "" or key == old["api_key"]):
        # Both URLs are canonical HTTPS URLs, with the default port elided.
        same_origin = parse.urlsplit(url).netloc == parse.urlsplit(old["base_url"]).netloc
        key = old["api_key"] if same_origin else ""
    if (not isinstance(key, str) or not re.fullmatch(r"[!-~]{0,1024}", key)
            or '"' in key or "\\" in key):
        raise ValueError
    value = row.get("timeout_s", old.get("timeout_s", timeout))
    return {"id": name, "base_url": url, "model_map": aliases, "api_key": key,
            "timeout_s": _timeout(value) if strict_timeout else _safe_timeout(value, timeout)}


def _contains_key(raw, channels):
    return any(ch["api_key"] and ch["api_key"].encode() in raw for ch in channels)


def _merge(old, patch, timeout, initial="", *, strict_timeout=True):
    if "revision" in patch or patch.keys() - _DEFAULTS.keys() or type(patch.get("enabled", False)) is not bool:
        raise ValueError
    cfg = {**old, **patch}
    if not isinstance(cfg["channels"], list) or len(cfg["channels"]) > 16:
        raise ValueError
    previous = {ch["id"]: ch for ch in old["channels"]}
    channels = [_channel(row, previous, timeout, strict_timeout=strict_timeout) for row in cfg["channels"]]
    names = {ch["id"] for ch in channels}
    if len(names) != len(channels):
        raise ValueError
    # Do not publish a key pasted into a URL, channel name or alias, including
    # a previous credential being cleared in this same transaction.
    visible = _encode([[ch["id"], ch["base_url"], ch["model_map"]] for ch in channels])
    if _contains_key(visible, channels + old["channels"]):
        raise ValueError
    if not previous and "active_channel" not in patch and initial in names:
        cfg["active_channel"] = initial
    active = cfg["active_channel"]
    if not isinstance(active, str) or (active and active not in names):
        raise ValueError
    cfg["channels"] = channels
    return cfg


def _public(cfg, blocked, timeout):
    rows = []
    for channel in cfg["channels"]:
        row = {key: channel[key] for key in ("id", "base_url", "model_map", "timeout_s")}
        row["has_api_key"] = bool(channel["api_key"])
        rows.append(row)
    return {"enabled": cfg["enabled"] and not blocked, "active_channel": cfg["active_channel"],
            "channels": rows, "host_blocked": blocked, "default_timeout_s": timeout,
            "revision": cfg["revision"]}


def _path(directory):
    path = Path(directory) / "channels.json"
    info = path.parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or (os.name != "nt" and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
        raise OSError
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path, None
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400
            or (os.name != "nt" and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
        raise OSError
    return path, info


def _load(ctx):
    reader = getattr(ctx, "read_private", None)
    if callable(reader):
        try:
            raw = reader("channels.json", max_bytes=_CONFIG_LIMIT)
        except FileNotFoundError:
            return dict(_DEFAULTS)
    else:
        if os.name == "nt":
            raise OSError("Private storage requires host ACL verification on Windows")
        directory = getattr(ctx, "data_dir", None)
        if not directory:
            return dict(_DEFAULTS)
        path, info = _path(directory)
        if info is None:
            return dict(_DEFAULTS)
        with path.open("rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise OSError
            raw = stream.read(_CONFIG_LIMIT + 1)
    if len(raw) > _CONFIG_LIMIT:
        raise OSError
    saved = _object(raw)
    revision = saved.pop("revision", 0)
    if type(revision) is not int or not 0 <= revision < 2**53:
        raise ValueError
    cfg = _merge(_DEFAULTS, saved, _DEFAULT_TIMEOUT_S, strict_timeout=False)
    cfg["revision"] = revision
    return cfg


def _save(ctx, cfg):
    raw = _encode(cfg)
    if len(raw) > _CONFIG_LIMIT:
        raise ValueError
    writer = getattr(ctx, "write_private", None)
    if callable(writer):
        writer("channels.json", raw)
        return
    if os.name == "nt":
        raise OSError("Private storage requires host ACL verification on Windows")
    directory = getattr(ctx, "data_dir", None)
    if not directory:
        raise OSError
    path, _ = _path(directory)
    temp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            os.fchmod(temp.fileno(), 0o600)
            temp.write(raw)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
    except OSError:
        Path(temp.name).unlink(missing_ok=True)
        raise


def _forward(req, channel, channels):
    payload = None
    if req.method == "POST":
        try:
            obj = _object(req.body)
            model, messages = obj.get("model"), obj.get("messages")
            if (not isinstance(model, str) or not _MODEL.fullmatch(model)
                    or not isinstance(messages, list) or not messages
                    or not all(isinstance(message, dict) for message in messages)
                    or obj.get("stream", False) is not False):
                raise ValueError
            obj["model"] = channel["model_map"].get(model, model)
            payload = _encode(obj)
            if len(payload) > _REQUEST_LIMIT:
                return 413, {"error": "payload_too_large"}
        except (ValueError, RecursionError):
            return 400, {"error": "invalid_chat_request"}
    try:
        result = _send(channel, req.subpath.removeprefix("v1/"), payload)
        field = "data" if payload is None else "choices"
        if "error" in result or not isinstance(result.get(field), list):
            raise ValueError
        # Re-encode decoded JSON to catch escaped reflections, including object keys.
        raw = _encode(result)
        if len(raw) > _RESPONSE_LIMIT or _contains_key(raw, channels) or b'"authorization":' in raw.lower():
            raise ValueError
        return result
    except error.HTTPError as exc:
        exc.close()
        return 502, {"error": "redirect_blocked" if 300 <= exc.code < 400 else "provider_error"}
    except (OSError, HTTPException, ValueError, RecursionError) as exc:
        if isinstance(getattr(exc, "reason", exc), TimeoutError):
            return 504, {"error": "provider_timeout"}
        return 502, {"error": "provider_unavailable"}


def register_hub(ctx):
    lock = Lock()
    closed = False

    def close():
        nonlocal closed
        with lock:
            closed = True

    def handle(req):
        if getattr(req, "direct_loopback_owner", False) is not True:
            return 403, {"error": "direct_loopback_owner_required"}
        if "authorization" in req.headers:
            return 403, {"error": "direct_loopback_owner_required"}
        if req.query:
            return 400, {"error": "unexpected_query"}
        settings = req.subpath in ("config", "active")
        if len(req.body) > (_CONFIG_LIMIT if settings else _REQUEST_LIMIT):
            return 413, {"error": "payload_too_large"}
        with lock:
            if closed:
                return 503, {"error": "extension_closed"}
            try:
                host = ctx.get_config()
                blocked = host.get("enabled", True) is not True
                timeout = _safe_timeout(host.get("timeout_s", _DEFAULT_TIMEOUT_S))
                cfg = _load(ctx)
            except (OSError, ValueError, RecursionError):
                return 503, {"error": "configuration_unavailable"}
            if settings:
                if req.method == "POST":
                    try:
                        patch = _object(req.body)
                        if "expected_revision" in patch:
                            expected = patch.pop("expected_revision")
                            if type(expected) is not int or expected < 0:
                                raise ValueError
                            if expected != cfg["revision"]:
                                return 409, {"error": "config_conflict", "revision": cfg["revision"]}
                        if req.subpath == "active" and (patch.keys() != {"active_channel"}
                                                       or not patch["active_channel"]):
                            raise ValueError
                        if blocked and patch.get("enabled") is True:
                            return 403, {"error": "forwarding_blocked_by_host"}
                        cfg = _merge(cfg, patch, timeout, host.get("active_channel", ""))
                        cfg["revision"] = cfg["revision"] + 1
                        _save(ctx, cfg)
                    except (ValueError, RecursionError):
                        return 400, {"error": "invalid_config"}
                    except OSError:
                        return 503, {"error": "storage_unavailable"}
                return _public(cfg, blocked, timeout)
            if blocked or not cfg["enabled"]:
                return 503, {"error": "forwarding_disabled"}
            channel = next((ch for ch in cfg["channels"] if ch["id"] == cfg["active_channel"]), None)
            if not channel:
                return 503, {"error": "no_active_channel"}
            if not channel["api_key"]:
                return 503, {"error": "api_key_required"}
        # A request uses a single snapshot. Never hold the settings lock across I/O.
        return _forward(req, channel, cfg["channels"])

    ctx.on_close(close)
    ctx.route("GET", "config", handle)
    ctx.route("POST", "config", handle)
    ctx.route("POST", "active", handle)
    ctx.route("GET", "v1/models", handle)
    ctx.route("POST", "v1/chat/completions", handle)
