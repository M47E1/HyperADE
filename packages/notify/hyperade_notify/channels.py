"""Build and send requests without exposing configuration in diagnostics."""

import base64
import hmac
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
from dataclasses import asdict, dataclass, field
from urllib.error import HTTPError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request

from .proxy import open_outbound

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
_AUTHORITY = re.compile(r"(?:\[[a-fA-F0-9:.]+\]|[a-zA-Z0-9.-]+)(?::[0-9]{1,5})?")
_HEADER = re.compile(r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+")
_LOCAL = tuple(map(ipaddress.ip_network, (
    "127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "100.64.0.0/10", "fd7a:115c:a1e0::/48",
)))
_CHANNELS = frozenset(("feishu", "dingtalk", "wecom", "telegram", "bark", "ntfy", "webhook"))
_RESERVED_HEADERS = frozenset((
    "host", "content-length", "transfer-encoding", "connection", "proxy-authorization",
    "content-type", "x-hyperade-signature",
))


class NotifyDeliveryError(RuntimeError):
    """A delivery failed; its endpoint and response are intentionally not included."""

    def __init__(self, message="Notification delivery failed", *, status=None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class ChannelRequest:
    url: str = field(repr=False)
    body: bytes = field(repr=False)
    headers: dict = field(repr=False)


def _url(value, allow_http):
    if (not isinstance(value, str) or not value.isascii() or _CONTROL.search(value)
            or any(c.isspace() or c in "\\#" for c in value)):
        raise ValueError("Invalid notification URL")
    try:
        parts = urlsplit(value)
        host = parts.hostname
        if (not host or not _AUTHORITY.fullmatch(parts.netloc) or parts.port == 0
                or parts.scheme not in ("http", "https")):
            raise ValueError
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
            labels = host.removesuffix(".").split(".")
            if (len(host) > 253 or not all(_LABEL.fullmatch(label) for label in labels)
                    or parts.netloc.startswith("[") or re.fullmatch(r"(?:0x[\da-f]+|\d+)", labels[-1], re.I)):
                raise ValueError
        else:
            if isinstance(address, ipaddress.IPv6Address) != parts.netloc.startswith("["):
                raise ValueError
            if (address.is_unspecified or address.is_multicast or address.is_link_local
                    or getattr(address, "ipv4_mapped", None) is not None
                    or (address.is_reserved and not address.is_loopback)):
                raise ValueError
        if parts.scheme == "http" and not (
            allow_http is True and (host == "localhost"
                                    or address is not None and any(address in net for net in _LOCAL))
        ):
            raise ValueError
        # Avoid resolving even a locally overridden "localhost" for plaintext delivery.
        if parts.scheme == "http" and host == "localhost":
            port = f":{parts.port}" if parts.port is not None else ""
            parts = parts._replace(netloc="127.0.0.1" + port)
        return parts
    except ValueError:
        raise ValueError("Invalid or disallowed notification URL") from None


def _custom_headers(values):
    result = {}
    seen = set()
    for name, value in values.items():
        if (not isinstance(name, str) or not _HEADER.fullmatch(name)
                or name.lower() in _RESERVED_HEADERS | seen
                or not isinstance(value, str) or _CONTROL.search(value)
                or any(ord(c) > 255 for c in value)):
            raise ValueError("Invalid notification header")
        seen.add(name.lower())
        result[name] = value
    return result


def _field(cfg, key):
    value = cfg[key]
    if not isinstance(value, str) or not value or _CONTROL.search(value):
        raise ValueError("Invalid notification field")
    return value


def _with_path(parts, suffix):
    return parts._replace(path=parts.path.rstrip("/") + suffix)


def format_request(config, message, *, now=None):
    """Accept a channel mapping with a 'type' (or 'channel') and return a POST request."""
    try:
        return _format(config, message, now)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        raise ValueError("Invalid notification configuration or message") from None


def _format(cfg, message, now):
    kind = cfg.get("type", cfg.get("channel"))
    if kind not in _CHANNELS:
        raise ValueError
    key = ("api_base" if kind == "telegram" else "server_url" if kind in ("bark", "ntfy")
           else "url" if kind == "webhook" or "webhook_url" not in cfg else "webhook_url")
    endpoint = cfg.get(key, "https://api.telegram.org" if kind == "telegram" else None)
    parts = _url(endpoint, cfg.get("allow_http"))
    text = f"{message.title}\n{message.body}" if message.body else message.title
    headers = {"Content-Type": "application/json; charset=utf-8"}
    secret = _field(cfg, "secret").encode() if cfg.get("secret") else b""
    if kind == "feishu":
        payload = {"msg_type": "text", "content": {"text": text}}
        if secret:
            stamp = str(int(time.time() if now is None else now))
            payload.update(timestamp=stamp, sign=base64.b64encode(
                hmac.digest(stamp.encode() + b"\n" + secret, b"", "sha256")).decode("ascii"))
    elif kind == "dingtalk":
        payload = {"msgtype": "text", "text": {"content": text}}
        if secret:
            stamp = str(int((time.time() if now is None else now) * 1000))
            sign = base64.b64encode(hmac.digest(secret, stamp.encode() + b"\n" + secret, "sha256"))
            query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                     if k not in ("timestamp", "sign")]
            # urlencode uses quote_plus on the Base64 value.
            parts = parts._replace(query=urlencode(query + [("timestamp", stamp), ("sign", sign)]))
    elif kind == "wecom":
        style = cfg.get("format", "text")
        if style not in ("text", "markdown"):
            raise ValueError
        limit = 2048 if style == "text" else 4096
        content = text.encode("utf-8")[:limit].decode("utf-8", "ignore")
        payload = {"msgtype": style, style: {"content": content}}
    elif kind == "telegram":
        token = _field(cfg, "bot_token")
        if not re.fullmatch(r"[0-9]+:[\w-]+", token, re.ASCII):
            raise ValueError
        parts = _with_path(parts, f"/bot{token}/sendMessage")
        chat = cfg["chat_id"]
        if type(chat) is not int:
            chat = _field(cfg, "chat_id")
        payload = {"chat_id": chat, "text": text}
    elif kind == "bark":
        parts = _with_path(parts, "/push")
        payload = {"device_key": _field(cfg, "device_key"), "title": message.title, "body": message.body}
        payload.update((k, _field(cfg, k)) for k in ("group", "level", "url") if k in cfg)
        if "url" in payload:
            _url(payload["url"], cfg.get("allow_http"))
    elif kind == "ntfy":
        topic = _field(cfg, "topic")
        if not re.fullmatch(r"[\w-]{1,64}", topic, re.ASCII):
            raise ValueError
        parts = _with_path(parts, "/" + quote(topic, safe=""))
        title = message.title
        if not title.isascii():
            title = "=?UTF-8?B?" + base64.b64encode(title.encode()).decode("ascii") + "?="
        fields = {"Title": title}
        if "token" in cfg:
            fields["Authorization"] = "Bearer " + _field(cfg, "token")
        if "priority" in cfg:
            fields["Priority"] = str(cfg["priority"])
        if "tags" in cfg:
            tags = cfg["tags"]
            fields["Tags"] = tags if isinstance(tags, str) else ",".join(tags)
        headers = {"Content-Type": "text/plain; charset=utf-8", **_custom_headers(fields)}
        return ChannelRequest(urlunsplit(parts), message.body.encode("utf-8"), headers)
    else:
        payload = asdict(message)
        headers.update(_custom_headers(cfg.get("headers", {})))
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if kind == "webhook" and secret:
        headers["X-HyperADE-Signature"] = "sha256=" + hmac.digest(secret, body, "sha256").hex()
    return ChannelRequest(urlunsplit(parts), body, headers)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Older Python releases classify some special-use and transition ranges as global.
_SPECIAL = tuple(map(ipaddress.ip_network, (
    "192.0.0.0/24", "192.88.99.0/24", "2001::/23", "2002::/16", "3fff::/20",
)))
_UNICAST_V6 = ipaddress.ip_network("2000::/3")


def _public_ip(value):
    ip = ipaddress.ip_address(value)
    if (not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified
            or ip.is_multicast or ip.is_reserved or any(ip in net for net in _SPECIAL)
            or ip.version == 6 and (ip not in _UNICAST_V6 or ip.scope_id is not None)):
        raise ValueError("Expected public push address")
    return ip


def resolve_push_endpoint(url):
    parts = _url(url, False)
    host = parts.hostname
    if len(url) > 3072 or host.rstrip(".").split(".")[-1] in ("localhost", "local"):
        raise ValueError("Invalid push endpoint")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        _public_ip(host)
    try:
        records = socket.getaddrinfo(host, parts.port or 443, type=socket.SOCK_STREAM)
    except OSError:
        raise ValueError("Cannot resolve push endpoint") from None
    if not records:
        raise ValueError("Cannot resolve push endpoint")
    for family, _, _, _, addr in records:
        if family not in (socket.AF_INET, socket.AF_INET6) or addr[1] != (parts.port or 443):
            raise ValueError("Invalid push address")
        _public_ip(addr[0])
    return parts, records[0][0], records[0][4]


def push_transport(request, *, timeout=10.0):
    """One direct TLS POST. Pin the checked numeric address, not a second lookup of the name."""
    try:
        parts, family, addr = resolve_push_endpoint(request.url)
        context = ssl.create_default_context()
        conn = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=timeout, context=context)
        conn.auto_open = False
        try:
            with socket.socket(family, socket.SOCK_STREAM) as raw:
                raw.settimeout(timeout)
                raw.connect(addr)
                peer = raw.getpeername()
                if _public_ip(peer[0]) != _public_ip(addr[0]) or peer[1] != addr[1]:
                    raise ValueError("Unexpected push peer")
                conn.sock = context.wrap_socket(raw, server_hostname=parts.hostname)
                target = urlunsplit(("", "", parts.path or "/", parts.query, ""))
                conn.request("POST", target, request.body, request.headers)
                with conn.getresponse() as response:
                    if not 200 <= response.status < 300:
                        raise NotifyDeliveryError(status=response.status)
                    return response.status
        finally:
            conn.close()
    except (OSError, ValueError, TypeError, http.client.HTTPException):
        raise NotifyDeliveryError() from None


def default_transport(request, *, timeout=5.0):
    """Send one POST; no redirects or response diagnostics, using safe system proxy."""
    try:
        post = Request(request.url, data=request.body, headers=request.headers, method="POST")
        with open_outbound(post, opener_handlers=(_NoRedirect(),), timeout=timeout) as response:
            return response.read(16 * 1024)
    except HTTPError as exc:
        exc.close()
    except (OSError, ValueError, TypeError, http.client.HTTPException):
        pass
    raise NotifyDeliveryError("Notification delivery failed")


def redacted_config(channels):
    """Expose only known, non-secret settings; mask endpoints in their entirety."""
    def public(key, value):
        if key in ("type", "channel") and isinstance(value, str) and value in _CHANNELS:
            return value
        if key == "allow_http" and type(value) is bool:
            return value
        if key == "format" and value in ("text", "markdown"):
            return value
        return "***"

    return [{key: public(key, value) for key, value in cfg.items()} for cfg in channels]
