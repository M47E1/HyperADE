"""Opt-in, single-hop HTTPS forwarding for a direct local Hub owner."""

import hmac
from http.client import HTTPException, HTTPSConnection
from io import StringIO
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
_DEFAULTS = {"enabled": False, "active_channel": "", "channels": [], "client_key": "", "revision": 0}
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
    text = raw if isinstance(raw, str) else raw.decode("utf-8")
    value = json.loads(text, object_pairs_hook=_unique, parse_constant=_no_constant)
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
            return bytes(data)
        data.extend(chunk)
    raise ValueError


def _send(channel, resource, payload, *, stream=False):
    url = channel["base_url"] + "/" + resource
    timeout = _safe_timeout(channel.get("timeout_s"))
    deadline = monotonic() + timeout
    opener = request.build_opener(request.ProxyHandler({}), _NoRedirect(), _PinnedHTTPS(_resolve(url)))
    headers = {"Accept": "text/event-stream" if stream else "application/json", "Accept-Encoding": "identity"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = request.Request(url, data=payload, headers=headers)
    req.add_unredirected_header("Authorization", "Bearer " + channel["api_key"])
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    with opener.open(req, timeout=remaining) as response:
        if stream and (response.status != 200 or len(response.headers.get_all("Content-Type", ())) != 1
                       or response.headers.get_content_type() != "text/event-stream"
                       or response.headers.get_content_charset("utf-8") != "utf-8"):
            raise ValueError
        raw = _read_response(response, deadline)
        return raw if stream else _object(raw)


def _timeout(value):
    if type(value) not in (int, float) or not 1 <= value <= 60:
        raise ValueError
    return value


def _safe_timeout(value, fallback=_DEFAULT_TIMEOUT_S):
    try:
        return _timeout(value)
    except ValueError:
        return fallback


def _key(value):
    if (not isinstance(value, str) or not re.fullmatch(r"[!-~]{0,1024}", value)
            or '"' in value or "\\" in value):
        raise ValueError
    return value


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
    value = row.get("timeout_s", old.get("timeout_s", timeout))
    return {"id": name, "base_url": url, "model_map": aliases, "api_key": _key(key),
            "timeout_s": _timeout(value) if strict_timeout else _safe_timeout(value, timeout)}


def _keys(cfg):
    values = [cfg["client_key"], *(ch["api_key"] for ch in cfg["channels"])]
    return [value.encode() for value in values if value]


def _merge(old, patch, timeout, initial="", *, loading=False):
    cfg = {**old, **patch}
    clear = False if loading else cfg.pop("clear_client_key", False)
    if "revision" in patch or cfg.keys() - _DEFAULTS.keys() or type(cfg["enabled"]) is not bool:
        raise ValueError
    replacement = _key(patch.get("client_key", ""))
    if type(clear) is not bool or (clear and replacement):
        raise ValueError
    cfg["client_key"] = "" if clear else replacement or old["client_key"]
    if not isinstance(cfg["channels"], list) or len(cfg["channels"]) > 16:
        raise ValueError
    previous = {ch["id"]: ch for ch in old["channels"]}
    channels = [_channel(row, previous, timeout, strict_timeout=not loading) for row in cfg["channels"]]
    names = {ch["id"] for ch in channels}
    if len(names) != len(channels):
        raise ValueError
    cfg["channels"] = channels
    # Do not publish a key pasted into a URL, channel name or alias, including
    # a previous credential being cleared in this same transaction.
    visible = _encode([[ch["id"], ch["base_url"], ch["model_map"]] for ch in channels])
    if any(key in visible for key in _keys(cfg) + _keys(old)):
        raise ValueError
    if not previous and "active_channel" not in patch and initial in names:
        cfg["active_channel"] = initial
    active = cfg["active_channel"]
    if not isinstance(active, str) or (active and active not in names):
        raise ValueError
    return cfg


def _public(cfg, blocked, timeout):
    rows = []
    for channel in cfg["channels"]:
        row = {key: channel[key] for key in ("id", "base_url", "model_map", "timeout_s")}
        row["has_api_key"] = bool(channel["api_key"])
        rows.append(row)
    return {"enabled": cfg["enabled"] and not blocked, "active_channel": cfg["active_channel"],
            "channels": rows, "host_blocked": blocked, "default_timeout_s": timeout,
            "has_client_key": bool(cfg["client_key"]), "revision": cfg["revision"]}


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
    cfg = _merge(_DEFAULTS, saved, _DEFAULT_TIMEOUT_S, loading=True)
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


def _authorized(values, key):
    if not values:
        return not key
    if len(values) != 1 or not isinstance(values[0], str):
        return False
    match = re.fullmatch(r"Bearer +([!-~]+)", values[0], re.ASCII | re.IGNORECASE)
    return match is not None and (not key or hmac.compare_digest(match[1], key))


def _check_bytes(raw, keys):
    if (len(raw) > _RESPONSE_LIMIT or any(key in raw for key in keys)
            or re.search(rb'"authorization"\s*:', raw, re.IGNORECASE)):
        raise ValueError


def _check_result(result, field, keys):
    if "error" in result or not isinstance(result.get(field), list):
        raise ValueError
    # Re-encode decoded JSON to catch escaped reflections, including object keys.
    _check_bytes(_encode(result), keys)


def _events(raw):
    """Read complete SSE data records without changing the bytes delivered to the client."""
    lines = []
    for line in StringIO(raw.decode("utf-8-sig"), newline=None):
        if line == "\n":
            if lines:
                yield "\n".join(lines)
                lines.clear()
            continue
        field, _, value = line.removesuffix("\n").partition(":")
        if field == "data":
            lines.append(value.removeprefix(" "))
        elif field == "event" and value.strip().lower() == "error":
            raise ValueError
        elif field not in ("", "event", "id", "retry"):
            raise ValueError
    if lines:
        raise ValueError  # Truncated event.


def _indexed(items):
    if not isinstance(items, list):
        raise ValueError
    for position, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError
        index = item.get("index", position)
        if type(index) is not int:
            raise ValueError
        yield index, item


def _check_stream(raw, keys):
    _check_bytes(raw, keys)  # Includes comments and event metadata.
    seen = done = False
    fragments = {}

    # Clients concatenate strings by choice and tool index, not by event.
    def collect(scope, fields):
        if not isinstance(fields, dict):
            raise ValueError
        for name, value in fields.items():
            if isinstance(value, str):
                fragments.setdefault((scope, name), []).append(value)

    for data in _events(raw):
        if done:
            raise ValueError
        if data == "[DONE]":
            done = True
            continue
        chunk = _object(data)
        _check_result(chunk, "choices", keys)
        seen = True
        for index, choice in _indexed(chunk["choices"]):
            delta = choice.get("delta")
            if delta is None:
                continue
            collect(index, delta)
            collect((index, None), delta.get("function_call") or {})
            for number, tool in _indexed(delta.get("tool_calls") or []):
                collect((index, number), tool.get("function") or {})
    if not seen:
        raise ValueError
    for parts in fragments.values():
        _check_bytes("".join(parts).encode(), keys)


def _forward(req, channel, keys):
    payload = None
    stream = False
    if req.method == "POST":
        try:
            obj = _object(req.body)
            model, messages = obj.get("model"), obj.get("messages")
            stream = obj.get("stream", False)
            if (not isinstance(model, str) or not _MODEL.fullmatch(model)
                    or not isinstance(messages, list) or not messages
                    or not all(isinstance(message, dict) for message in messages)
                    or type(stream) is not bool):
                raise ValueError
            obj["model"] = channel["model_map"].get(model, model)
            payload = _encode(obj)
            if len(payload) > _REQUEST_LIMIT:
                return 413, {"error": "payload_too_large"}
        except (ValueError, RecursionError):
            return 400, {"error": "invalid_chat_request"}
    try:
        result = _send(channel, req.subpath.removeprefix("v1/"), payload, stream=stream)
        if stream:
            _check_stream(result, keys)
            return 200, {"Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-store",
                         "X-Content-Type-Options": "nosniff"}, result
        _check_result(result, "data" if payload is None else "choices", keys)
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
        settings = req.subpath in ("config", "active")
        auth = [value for name, value in req.headers.items() if name.lower() == "authorization"]
        if settings and auth:
            return 403, {"error": "direct_loopback_owner_required"}
        if req.query:
            return 400, {"error": "unexpected_query"}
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
            if not _authorized(auth, cfg["client_key"]):
                return 401, {"error": "invalid_client_key"}
            if blocked or not cfg["enabled"]:
                return 503, {"error": "forwarding_disabled"}
            channel = next((ch for ch in cfg["channels"] if ch["id"] == cfg["active_channel"]), None)
            if not channel:
                return 503, {"error": "no_active_channel"}
            if not channel["api_key"]:
                return 503, {"error": "api_key_required"}
        # A request uses a single snapshot. Never hold the settings lock across I/O.
        return _forward(req, channel, _keys(cfg))

    ctx.on_close(close)
    ctx.route("GET", "config", handle)
    ctx.route("POST", "config", handle)
    ctx.route("POST", "active", handle)
    ctx.route("GET", "v1/models", handle)
    ctx.route("POST", "v1/chat/completions", handle)
