"""Safe system proxy resolution and single-fallback outbound HTTP opener."""

import errno
import fnmatch
import ipaddress
import os
import re
import ssl
import sys
import urllib.request
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request

try:
    import winreg
except ImportError:
    winreg = None

_WIN_INET_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
_DIRECT_NETS = tuple(map(ipaddress.ip_network, (
    "127.0.0.0/8", "::1/128",
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "169.254.0.0/16", "fe80::/10",
    "100.64.0.0/10", "fc00::/7",
    "0.0.0.0/8", "::/128",
)))
_PROXY_CONNECT_ERRORS = (ConnectionRefusedError, ConnectionResetError, ConnectionAbortedError, TimeoutError)
_PROXY_ERRNOS = frozenset(filter(None, (
    getattr(errno, name, None) for name in (
        "ECONNREFUSED", "ECONNRESET", "ECONNABORTED", "ETIMEDOUT", "EHOSTUNREACH", "ENETUNREACH", "EHOSTDOWN",
        "WSAECONNREFUSED", "WSAECONNRESET", "WSAECONNABORTED", "WSAETIMEDOUT", "WSAEHOSTUNREACH", "WSAENETUNREACH",
    )
)))


def _parse_host(url: str):
    if not isinstance(url, str):
        return None, None, None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None, None, None
    if not parts.hostname:
        return None, None, None
    host = parts.hostname.rstrip(".").lower()
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
    except ValueError:
        ip = None
    if port is None:
        port = 443 if parts.scheme.lower() == "https" else 80 if parts.scheme.lower() == "http" else None
    return host, ip, port


def _is_builtin_direct(host: str, ip) -> bool:
    if host == "localhost" or host.endswith((".localhost", ".local")):
        return True
    if ip is not None:
        return ip.is_loopback or ip.is_link_local or ip.is_unspecified or any(ip in net for net in _DIRECT_NETS)
    return False


def _matches_override(host: str, ip, port: int | None, raw: str) -> bool:
    for token in re.split(r"[,;\s]+", raw):
        entry = token.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        if entry == "<local>":
            if ip is None and "." not in host:
                return True
            continue
        if "/" in entry:
            try:
                net = ipaddress.ip_network(entry, strict=False)
            except ValueError:
                continue
            if ip is not None and ip.version == net.version and ip in net:
                return True
            continue
        entry_port = None
        if entry.startswith("[") and "]" in entry:
            entry, rest = entry[1:].split("]", 1)
            entry_port = rest[1:] if rest.startswith(":") else None
        elif entry.count(":") == 1:
            maybe_host, maybe_port = entry.rsplit(":", 1)
            if maybe_port.isdigit() or maybe_port == "*":
                entry, entry_port = maybe_host, maybe_port
        if entry_port and entry_port != "*" and (port is None or str(port) != entry_port):
            continue
        entry = entry.rstrip(".")
        if not entry:
            continue
        if "*" in entry:
            if fnmatch.fnmatchcase(host, entry):
                return True
        elif entry.startswith("."):
            if host == entry[1:] or host.endswith(entry):
                return True
        elif host == entry or (ip is None and host.endswith("." + entry)):
            return True
        elif ip is not None:
            try:
                if ip == ipaddress.ip_address(entry):
                    return True
            except ValueError:
                pass
    return False


def _validate_proxy(raw: str | None) -> str | None:
    if not isinstance(raw, str) or not raw or any(ord(c) <= 32 or ord(c) >= 127 or c == "\\" for c in raw):
        return None
    try:
        parts = urlsplit(raw if "://" in raw else "http://" + raw)
        port = parts.port
    except ValueError:
        return None
    scheme, host = parts.scheme.lower(), parts.hostname
    if (scheme not in ("http", "https") or not host
            or parts.username is not None or parts.password is not None
            or parts.path not in ("", "/") or parts.query or parts.fragment
            or (port is not None and not 1 <= port <= 65535)):
        return None
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return None
        expected = f"[{host}]"
    else:
        expected = host
    if port is not None:
        expected = f"{expected}:{port}"
    if parts.netloc.lower() != expected:
        return None
    return f"{scheme}://{expected}"


def _read_windows_registry() -> tuple[str | None, str]:
    if winreg is None:
        return None, ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_INET_KEY) as key:
            if not winreg.QueryValueEx(key, "ProxyEnable")[0]:
                return None, ""
            server = winreg.QueryValueEx(key, "ProxyServer")[0]
            try:
                override = winreg.QueryValueEx(key, "ProxyOverride")[0]
            except OSError:
                override = ""
    except OSError:
        return None, ""
    return (server if isinstance(server, str) else None), (override if isinstance(override, str) else "")


def _pick_registry_proxy(server: str | None, scheme: str) -> str | None:
    if not server:
        return None
    if "=" not in server:
        return server.strip(" ")
    mapping = {}
    for item in server.split(";"):
        if "=" in item:
            proto, value = item.split("=", 1)
            if proto.strip() and value.strip(" "):
                mapping[proto.strip().lower()] = value.strip(" ")
    return mapping.get(scheme)


def _system_proxy(scheme: str) -> tuple[str | None, str]:
    if winreg is not None:
        server, override = _read_windows_registry()
        return _pick_registry_proxy(server, scheme), override
    getter = (getattr(urllib.request, "getproxies_macosx_sysconf", None)
              or getattr(urllib.request, "getproxies_registry", None)
              or (None if sys.flags.ignore_environment else urllib.request.getproxies))
    if getter is None:
        return None, ""
    try:
        return (getter() or {}).get(scheme), ""
    except Exception:
        return None, ""


def is_direct_target(url: str, override: str | None = None) -> bool:
    host, ip, port = _parse_host(url)
    if not host or _is_builtin_direct(host, ip):
        return True
    if override is not None:
        return _matches_override(host, ip, port, override)
    if not sys.flags.ignore_environment:
        env_no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
        if env_no_proxy and _matches_override(host, ip, port, env_no_proxy):
            return True
    if winreg is not None:
        _, reg_override = _read_windows_registry()
        if reg_override and _matches_override(host, ip, port, reg_override):
            return True
    return False


def resolve_proxy(url: str) -> str | None:
    host, ip, port = _parse_host(url)
    if not host or _is_builtin_direct(host, ip):
        return None
    scheme = urlsplit(url).scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if not sys.flags.ignore_environment:
        env_no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
        if env_no_proxy and _matches_override(host, ip, port, env_no_proxy):
            return None
        keys = ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy") if scheme == "https" else (
            "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"
        )
        for key in keys:
            if val := os.environ.get(key):
                return _validate_proxy(val)
    raw, reg_override = _system_proxy(scheme)
    if reg_override and _matches_override(host, ip, port, reg_override):
        return None
    return _validate_proxy(raw)


def _is_proxy_connect_error(exc: BaseException) -> bool:
    if isinstance(exc, HTTPError):
        return False
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, ssl.SSLError):
        return False
    if isinstance(reason, _PROXY_CONNECT_ERRORS):
        return True
    return isinstance(reason, OSError) and (
        reason.errno in _PROXY_ERRNOS or getattr(reason, "winerror", None) in _PROXY_ERRNOS
    )


def _clone_request(request):
    if not isinstance(request, Request):
        return request
    clone = Request(
        request.full_url, data=request.data, headers=dict(request.headers),
        origin_req_host=request.origin_req_host, unverifiable=request.unverifiable,
        method=request.get_method(),
    )
    for key, value in request.unredirected_hdrs.items():
        clone.add_unredirected_header(key, value)
    return clone


class _ExplicitProxyHandler(ProxyHandler):
    def proxy_open(self, req, proxy, type):
        if is_direct_target(req.full_url):
            return None
        orig_type = req.type
        parts = urlsplit(proxy)
        req.set_proxy(parts.netloc, parts.scheme)
        if orig_type == parts.scheme or orig_type == "https":
            return None
        return self.parent.open(req, timeout=req.timeout)


def open_outbound(request, *, opener_handlers=(), timeout, allow_proxy=True):
    url = request.full_url if isinstance(request, Request) else str(request)
    proxy = resolve_proxy(url) if allow_proxy else None
    if not proxy:
        return urllib.request.build_opener(ProxyHandler({}), *opener_handlers).open(request, timeout=timeout)
    started = monotonic()
    try:
        return urllib.request.build_opener(
            _ExplicitProxyHandler({"http": proxy, "https": proxy}), *opener_handlers
        ).open(_clone_request(request), timeout=timeout)
    except HTTPError:
        raise
    except (URLError, TimeoutError, ConnectionError, OSError) as exc:
        if not _is_proxy_connect_error(exc):
            raise
        remaining = None if timeout is None else max(1.0, timeout - (monotonic() - started))
        return urllib.request.build_opener(ProxyHandler({}), *opener_handlers).open(request, timeout=remaining)
