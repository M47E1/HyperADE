"""HTTP/1.1, browser tickets, ingress policy, and SSE streaming."""

import hashlib
import hmac
import http.client
import ipaddress
import re
import socket
import sqlite3
import sys
from concurrent.futures import Future
from contextlib import nullcontext, suppress
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tempfile import SpooledTemporaryFile
from threading import BoundedSemaphore, Thread
from urllib.parse import parse_qs, unquote, urlsplit
from xml.etree.ElementTree import ParseError

from hyperade_adapter_base import AdapterError, utc_now
from hyperade_drop import HEADER_OFFSET, HEADER_SESSION, ChunkInput, DropError
from hyperade_drop.outbox import Download
from hyperade_loopback_auth import (
    HEADER_NONCE,
    HEADER_PROOF,
    HEADER_TOKEN,
    BrowserSessions,
    accepts,
    create,
    default_token_path,
    proof,
)
from hyperade_mesh_auth import HEADER_MAC, HEADER_NONCE as MESH_NONCE, HEADER_SESSION_ID, HEADER_TIMESTAMP
from hyperade_notify import webpush
from hyperade_ephemeral_worker.worker import (
    API as EPHEMERAL_API, CHAT_LIMIT, CHUNK_LIMIT, EXEC_REQUEST_LIMIT, endpoint_parts,
)
from hyperade_ops_dx import startup_path
from hyperade_ops_dx.export_thread import export_thread
from hyperade_ops_dx.second_look import SECOND_LOOK_LIMIT
from hyperade_ops_dx.task_handoff import (
    HANDOFF_LIMITS, HANDOFF_ORIGIN_HEADER, MAX_HANDOFF_RESPONSE_BYTES, HandoffError,
    decode_handoff_request, decode_prepared_handoff,
)
from hyperade_adapter_base.protocol import reject_room_fields
from hyperade_protocol import DEFAULT_MAX_JSON_BYTES, decode_json, encode_json, validate_adapter_id, validate_node_id
from hyperade_protocol.extensions import extension_query
from hyperade_protocol.listeners import BorrowedListener, tailnet_ipv4
from hyperade_qr import build_public_https_url

from . import __version__, automations, verify
from .access import extract_access_jwt
from .approvals import APPROVAL_LIMIT, APPROVALS_PREFIX, handle_approval_route
from .assets import THEME_LIMIT, THEME_TYPES, serve_theme
from .auth_tiers import FULL_ACCESS_TURN, VERIFY_PROFILES_GET, VERIFY_PROFILES_PUT, VERIFY_RUN, require_loopback_owner
from .demo import DemoNode
from .ephemeral import (COMPUTE_METHODS, COMPUTE_ROUTE, EPHEMERAL_EXEC_ROUTE, INVITE,
                        QUICK_TUNNEL, REVERSE_ROUTES, WORKER, EphemeralNode)
from .extensions import EXTENSION_DELETE, extension_listing, manage_extension, node_extension_headers
from .gateway import (AGENT_MANAGEMENT, CHECKPOINT_ROUTE, FILES_ROUTE, GIT_ACTION_ROUTE, OUTBOX_DELETE, OUTBOX_NOTIFY,
                      TERMINAL_HEADERS, TERMINAL_ROUTE, THREAD_EXPORT, THREAD_SECOND_LOOK, WORKTREE_DELETE)
from .local import OPEN_TARGETS, EmbeddedNode, chunk_args, launch_workspace, object_body
from .made_service import MADE_ROUTE, handle_made
from .notify import NOTIFY_LIMIT
from .paths import STARTUP_HEADER, startup_id
from .room_broker import ROOM_MCP, handle_room_mcp
from .room_runner import ROOM_DELETE, handle_rooms
from .setup import SETUP_LIMIT
from .ssh_nodes import SSH_ROOT
from .stt import composer_route, handle_composer_route
from .remote import MEDIA_LIMIT, PREFIX, SSE, CursorReset, RemoteNode, reply

COOKIE = "hyperade_session"
CLIPS = "/api/drop/clips"
_UPDATE_CHECK_TIMEOUT = 18.0
_RECOVERY_HTML = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>HyperADE · 401 authentication_required</title>
<style>:root{color-scheme:light dark}body{max-width:38rem;margin:10vh auto;padding:1rem;font:1rem/1.6 system-ui}code{background:#8882;padding:.2em}</style>
<h1>HyperADE</h1><code>401 authentication_required</code>
<p>本机 Hub 已重启或浏览器会话已过期。请从桌面应用或系统托盘重新打开 HyperADE，
或运行 <code>hyperade up --open</code> 打开新的授权入口。</p>
<p lang="en">The local Hub restarted or your browser session expired. Reopen HyperADE
from the desktop app or system tray, or run <code>hyperade up --open</code> for a newly authorized session.</p></html>""".encode()
_HANDOFF = {"/api/handoff/" + action: action for action in HANDOFF_LIMITS}
_CLIP_DELETE = re.compile(CLIPS + r"/[0-9a-f]{32}")
_PUSH = "/api/notify/webpush/"
_PUSH_DELETE = re.compile(_PUSH + r"subscribe/([A-Za-z0-9_-]{1,80})")
_INBOX_RESOLVE = re.compile(r"/api/inbox/([A-Za-z0-9_-]{1,128})/resolve")
UPDATE = "/api/system/update/"
OPEN_WORKSPACE = "/api/local/open-workspace"
_FIREWALL = "/api/setup/firewall"
_LAN_SECURITY = "/api/setup/lan-security"
_PROFILE_ROUTES = {VERIFY_PROFILES_GET[:2], VERIFY_PROFILES_PUT[:2]}
_VERIFY_RUN = re.compile(r"/api/nodes/([^/]+)/agents/([^/]+)" + VERIFY_RUN.path)
_VERIFY_LIMIT = 16 << 10
_SETUP_ROUTES = {
    "/api/setup/state": "GET", "/api/setup/rescan": "POST",
    _FIREWALL: "GET", _LAN_SECURITY: "GET",
    "/api/setup/custom-acp": "POST", "/api/setup/ext-dirs": "POST",
    "/api/mesh/host-node": "GET", "/api/mesh/host-node/enable": "POST",
    "/api/mesh/host-node/code": "POST", "/api/mesh/host-node/disable": "POST",
    "/api/onboarding/mobile-access": "POST",
    "/api/onboarding/cloudflare": "GET",
    "/api/onboarding/cloudflare/config": "POST",
    "/api/onboarding/cloudflare/toggle": "POST",
    "/api/onboarding/cloudflare/rescan": "POST",
}


def _request_path(raw):
    parts = [unquote(segment, errors="strict") for segment in raw.split("/")]
    for i, segment in enumerate(parts):
        if re.search(r"[%\\\x00-\x1f\x7f]", segment) or segment in (".", ".."):
            raise ValueError("Invalid path segment")
        if "/" in segment:
            if not (i == 7 and parts[:3] == ["", "api", "nodes"] and parts[4] == "agents"
                    and parts[6] == "threads"
                    and (parts[8:] in ([], ["steer"], ["stop"], ["approve"], ["export"], ["second-look"]) or CHECKPOINT_ROUTE.fullmatch(raw))
                    and all(p not in ("", ".", "..") for p in segment.split("/"))):
                raise ValueError("Encoded separator outside a thread ID")
            validate_node_id(parts[3])
            validate_adapter_id(parts[5])
    return "/".join(parts)


class GatewayServer(BorrowedListener, ThreadingHTTPServer):
    request_queue_size = 64

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)

    def __init__(self, address, gateway, *, token=None, isolated_token=False, primary=None, tunnel=None,
                 ephemeral_only=False):
        self.gateway = gateway
        self.tunnel_mode = tunnel is not None
        self.ephemeral_only = bool(ephemeral_only)
        self.ephemeral_host = None
        if self.tunnel_mode and self.ephemeral_only:
            raise ValueError("Invalid isolated listener mode")
        if self.ephemeral_only:
            if (primary is None or primary.borrowed or gateway is not primary.gateway
                    or address[0] != "127.0.0.1" or address[1] == primary.server_port):
                raise ValueError("Invalid isolated ephemeral listener")
            self._slots = BoundedSemaphore(64)
            self.ephemeral_replies = primary.ephemeral_replies
        elif self.tunnel_mode:
            hostname, self.tunnel_access = tunnel
            self.tunnel_host = hostname.lower() if isinstance(hostname, str) else None
            build_public_https_url(self.tunnel_host)
            if (primary is None or primary.borrowed or gateway is not primary.gateway
                    or address[0] != "127.0.0.1" or address[1] == primary.server_port):
                raise ValueError("Invalid isolated tunnel listener")
            self._slots, self.drop_spools = BoundedSemaphore(64), BoundedSemaphore(4)
        elif primary is not None:
            if (not tailnet_ipv4(address[0]) or address[1] != primary.server_port
                    or gateway is not primary.gateway or not primary.loopback_only):
                raise ValueError("Invalid secondary Tailscale listener")
            self.browser, self.token = primary.browser, primary.token
            self._slots, self.drop_spools = primary._slots, primary.drop_spools
            self.ephemeral_replies = primary.ephemeral_replies
        else:
            self.browser = BrowserSessions()
            self._slots, self.drop_spools = BoundedSemaphore(64), BoundedSemaphore(4)
            self.ephemeral_replies = BoundedSemaphore(4)
        # Mobile and primary share the same 64 slots; reserve 24 for non-SSE traffic.
        self._sse_slots = (primary._sse_slots if primary is not None and self._slots is primary._slots
                           else BoundedSemaphore(40))
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, Handler, borrowed=primary is not None)
        if not self.borrowed:
            gateway.port, gateway.bound_host = self.server_port, address[0]
            try:
                gateway._verify_instance()
                if token is None and not isolated_token:
                    startup_path(default_token_path().parent)
                self.token = token if token is not None else create(isolated=isolated_token)
                gateway.attach_primary(self)
            except BaseException:
                self.server_close()
                raise

    @property
    def loopback_only(self):
        return ipaddress.ip_address(self.server_address[0]).is_loopback

    def mobile_listener(self, ip):
        return GatewayServer((ip, self.server_port), self.gateway, primary=self)

    def tunnel_listener(self, port, hostname, access_verifier):
        return GatewayServer(("127.0.0.1", port), self.gateway, primary=self,
                             tunnel=(hostname, access_verifier))

    def ephemeral_listener(self, port=0):
        return GatewayServer(("127.0.0.1", port), self.gateway, primary=self, ephemeral_only=True)

    def verify_request(self, request, client_address):
        if self.tunnel_mode or self.ephemeral_only:
            return not self.listener_closed.is_set() and ipaddress.ip_address(client_address[0]).is_loopback
        return super().verify_request(request, client_address)

    def server_close(self):
        try:
            if not self.borrowed:
                self.gateway.close()
        finally:
            super().server_close()

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, *_):
        pass  # Do not log URL tickets, queries, or credential-bearing requests.

    def _one(self, name, default=None):
        values = self.headers.get_all(name, [])
        if len(values) > 1:
            raise ValueError("Duplicate HTTP header")
        return values[0] if values else default

    def _send(self, result):
        status, headers, data = result
        srv = getattr(self, "server", None)
        if getattr(srv, "tunnel_mode", False) is True or getattr(srv, "ephemeral_only", False) is True:
            headers = {k: v for k, v in headers.items() if k.lower() != "cache-control"}
            headers["Cache-Control"] = "private, no-store"
        if isinstance(data, Download):
            return data.send(self, status, headers)
        self.send_response(status)
        for k, v in headers.items():
            if status == 304 or k.lower() != "content-length":
                self.send_header(k, v)
        if status != 304:
            self.send_header("Content-Length", str(len(data)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD" and status != 304:
            self.wfile.write(data)

    def _html_navigation(self):
        if (self.command not in ("GET", "HEAD") or urlsplit(self.path).path not in ("/", "/index.html")
                or len(self.headers.get_all("Sec-Fetch-Mode", [])) > 1
                or self.headers.get("Sec-Fetch-Mode", "").strip().lower() not in ("", "navigate")
                or len(self.headers.get_all("Sec-Fetch-Dest", [])) > 1
                or self.headers.get("Sec-Fetch-Dest", "").strip().lower() not in ("", "document")):
            return False
        for item in ",".join(self.headers.get_all("Accept", [])).lower().split(","):
            mime, *params = item.split(";")
            if mime.strip() == "text/html" and not any(re.fullmatch(r"q\s*=\s*0(?:\.0*)?", p.strip()) for p in params):
                return True
        return False

    def _deny(self, status, error):
        if (status != 413 and not getattr(self, "_body_read", False)
                and getattr(self, "command", "") in ("POST", "PUT", "PATCH", "DELETE")):
            self._drain_reject()
        self.close_connection = True
        try:
            if status == 401 and error == "authentication_required" and self._html_navigation():
                return self._send((401, {
                    "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
                }, _RECOVERY_HTML))
            self._send(reply({"error": error}, status))
        except OSError:
            pass

    def _length(self):
        length = self._one("Content-Length", "0")
        if not re.fullmatch(r"[0-9]{1,10}", length):
            raise ValueError("Invalid content length")
        return int(length)

    def _body(self, limit):
        size = self._length()
        if size > limit:
            raise DropError(413, "Payload too large")
        self._body_read = True
        data = self.rfile.read(size)
        if len(data) != size:
            raise ValueError("Incomplete request body")
        return data

    def _drain_reject(self, limit=16384):
        if getattr(self, "_body_read", False):
            return
        self._body_read = True
        try:
            if self._one("Transfer-Encoding") is not None:
                self.close_connection = True
                return
            size = self._length()
            if 0 < size <= limit:
                if len(self.rfile.read(size)) != size:
                    self.close_connection = True
            elif size > limit:
                self.close_connection = True
        except (OSError, ValueError, DropError):
            self.close_connection = True

    def _ingress(self, gateway):
        peer = ipaddress.ip_address(self.client_address[0])
        peer = getattr(peer, "ipv4_mapped", None) or peer
        host = self._one("Host", "")
        if not host or not re.fullmatch(r"[A-Za-z0-9.\-\[\]:]+", host):
            return None
        srv = getattr(self, "server", None)
        if getattr(srv, "ephemeral_only", False) is True:
            return None
        if getattr(srv, "tunnel_mode", False) is True:
            origin = self._one("Origin")
            if (srv.listener_closed.is_set() or not peer.is_loopback or host.lower() != srv.tunnel_host
                    or origin not in (None, "https://" + srv.tunnel_host)):
                return None
            if self._one("Sec-Fetch-Site", "").strip().lower() == "cross-site":
                # A provider login redirect may stay cross-site all the way back.
                if not (self.command == "GET" and self.requestline.split()[1] == "/" and origin is None
                        and self._one("Sec-Fetch-Mode") == "navigate"
                        and self._one("Sec-Fetch-Dest") == "document"):
                    return None
            return peer
        hostname = urlsplit("//" + host).hostname
        bound = ipaddress.ip_address(self.connection.getsockname()[0])
        bound = getattr(bound, "ipv4_mapped", None) or bound
        if not any(peer in network for network in gateway.networks):
            return None
        if getattr(getattr(self, "server", None), "borrowed", False) is True:
            if (self.server.listener_closed.is_set() or not tailnet_ipv4(str(peer))
                    or host not in (str(bound), f"{bound}:{self.server.server_port}")):
                return None
        if self._one("Sec-Fetch-Site", "").strip().lower() == "cross-site":
            return None
        origin = self._one("Origin")
        if origin not in (None, "http://" + host, "https://" + host):
            return None
        if peer.is_loopback and hostname not in {"localhost", str(bound)}:
            return None
        if not peer.is_loopback and gateway.ingress == "tailscale-direct" and hostname != str(bound):
            return None
        return peer

    def _ephemeral_ingress(self, gateway):
        if self._one("Sec-Fetch-Site", "").strip().lower() == "cross-site":
            return None
        srv = getattr(self, "server", None)
        if getattr(srv, "ephemeral_only", False) is True:
            peer = ipaddress.ip_address(self.client_address[0])
            peer = getattr(peer, "ipv4_mapped", None) or peer
            host = self._one("Host", "")
            expected = srv.ephemeral_host
            if (srv.listener_closed.is_set() or not peer.is_loopback or not expected
                    or not host or host != expected
                    or self._one("Origin") is not None):
                return None
            return peer
        if getattr(srv, "borrowed", False) is True:
            return self._ingress(gateway) if self._one("Origin") is None else None
        peer = ipaddress.ip_address(self.client_address[0])
        peer = getattr(peer, "ipv4_mapped", None) or peer
        host = self._one("Host", "")
        if (not host or not re.fullmatch(r"[A-Za-z0-9.\-\[\]:]+", host)
                or not any(peer in network for network in gateway.networks)
                or self._one("Origin") is not None):
            return None
        try:
            endpoint_parts("https://" + host)
        except ValueError:
            return None
        return peer

    def _tunnel_exp(self, access):
        try:
            header = self._one("Cf-Access-Jwt-Assertion")
            jwt = extract_access_jwt(header, self._one("Cookie", "") if header is None else None)
        except ValueError:
            return None
        return access.verify_exp(jwt)

    def _owner(self, peer, token):
        hub, srv = self.server.gateway, self.server
        if peer.is_loopback:
            if token:
                return True
            cookie = SimpleCookie(self._one("Cookie", ""))
            return COOKIE in cookie and srv.browser.accepts(cookie[COOKIE].value)
        return hub.ingress == "tailscale-direct" or hub.access.verify(self._one("Cf-Access-Jwt-Assertion"))

    def _verify_startup_dir(self):
        hub = self.server.gateway
        try:
            hub._instance_lock.verify_dir(hub.data)
        except OSError:
            raise AdapterError(409, "startup_changed", "Hub data directory changed") from None

    def _startup_id(self):
        # Caller holds the registry and mode locks, in that order.
        hub = self.server.gateway
        self._verify_startup_dir()
        return startup_id(self.server.token, hub.data, hub.config, hub.registry, hub._startup_ext_dirs,
                          hub.web_dist, hub.demo_mode, hub._mode_epoch,
                          self.server.server_address, self.server.loopback_only)

    def _issue_ticket(self):
        expected = self._one(STARTUP_HEADER)
        probed = getattr(self, "_startup_probe", None)
        hub = self.server.gateway
        with hub.lock, hub._mode_cv:
            if expected is None and probed is None:  # Ordinary non-launcher ticket exchange.
                self._verify_startup_dir()
                return self.server.browser.issue()
            if (self.server.borrowed or not self.server.loopback_only
                    or hub._mode_switching or hub._closing or hub.closed.is_set()
                    or not accepts(probed, expected) or not accepts(self._startup_id(), expected)):
                raise AdapterError(409, "startup_changed", "Hub mode or configuration changed")
            return self.server.browser.issue()

    def _primary_local(self, peer):
        srv = self.server
        if not peer.is_loopback or srv.borrowed or not srv.loopback_only or srv.gateway.demo_mode:
            return False
        if any(key.lower().startswith(("cf-", "x-forwarded-", "x-tailscale-", "tailscale-user"))
               or key.lower() in ("forwarded", "via", "x-real-ip") for key in self.headers):
            return False
        host = self._one("Host", "").lower()
        bound = srv.server_address[0]
        address = f"[{bound}]" if ":" in bound else bound
        if host not in {f"{address}:{srv.server_port}", f"localhost:{srv.server_port}"}:
            return False
        return self._one("Origin") in (None, "http://" + host) and self._one("Sec-Fetch-Site") in (None, "none", "same-origin")

    def _mobile(self):
        return (self._one("Sec-CH-UA-Mobile") == "?1"
                or re.search(r"Mobile|Android|iPhone|iPad", self._one("User-Agent", ""), re.I))

    def _direct_desktop(self, peer):
        return (self.server is self.server.gateway._primary and self._primary_local(peer)
                and not self._mobile() and "Authorization" not in self.headers
                and "X-HyperADE-Room-Token" not in self.headers)

    def _update_route(self, path, url, peer, *, epoch=None):
        srv, hub = self.server, self.server.gateway
        if not self._primary_local(peer):
            return self._deny(403, "local_update_only")
        token = accepts(srv.token, self._one(HEADER_TOKEN))
        if not self._owner(peer, token):
            return self._deny(401, "authentication_required")
        if url.path != path:
            return self._deny(400, "invalid_request")
        floor = hub.log.floor

        def publish(kind, payload):
            if not hub.demo_mode and not hub.closed.is_set():
                hub.log.add({"type": kind, "ts": utc_now(), "node_id": "hub", "adapter_id": "system",
                             "payload": payload}, floor=floor, local_only=True)

        if path == UPDATE + "check" and self.command == "GET":
            if url.query not in ("", "force=0", "force=1"):
                return self._deny(400, "invalid_request")

            updater = hub.updater

            def check():
                try:
                    future.set_result(updater.check(force=url.query == "force=1", announce=publish))
                except Exception as exc:
                    future.set_exception(exc)
                finally:
                    with hub.lock:
                        updater._pending_check = None

            # A caller timing out does not cancel the shared GitHub request.
            with hub.lock:
                pending = getattr(updater, "_pending_check", None)
                if pending is None:
                    future = Future()
                    worker = Thread(target=check, daemon=True)
                    worker.start()
                    updater._pending_check = worker, future
                else:
                    worker, future = pending
            worker.join(_UPDATE_CHECK_TIMEOUT)
            if worker.is_alive():
                return self._send(reply(dict(status="offline", current_version=__version__, latest_version=None,
                                             update_available=False, deployment_mode="unknown", sha256_status="unavailable",
                                             asset=None, timed_out=True)))
            return self._send(reply(future.result()))
        if path == UPDATE + "apply" and self.command == "POST":
            # Only the native shell (or explicit primary-token client) may stage a binary.
            if not token or self._one("Origin") is not None:
                return self._deny(403, "desktop_update_only")
            if url.query:
                return self._deny(400, "invalid_request")
            self._require_json()
            data = object_body(self._body(1024))
            if data.keys() != {"target_version"} or not isinstance(data["target_version"], str):
                return self._deny(400, "invalid_request")
            with hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                 demo_error=("update_interrupted", 409, "Update interrupted in demo mode")):
                try:
                    result = hub.updater.prepare(data["target_version"], progress=lambda stage, percent:
                                                 publish("system.update_progress", {"stage": stage, "percent": percent}))
                except ValueError as exc:
                    error = str(exc)
                    if not re.fullmatch(r"[a-z_]+", error):
                        error = "invalid_update_artifact"
                    return self._deny(409, error)
                if hub.demo_mode or hub.closed.is_set() or hub.log.floor != floor:
                    return self._deny(409, "update_interrupted")
                return self._send(reply(result))
        return self._deny(405, "method_not_allowed")

    def _ephemeral(self, path, url):
        hub, srv = self.server.gateway, self.server
        try:
            peer = self._ephemeral_ingress(hub)
            if peer is None:
                self._drain_reject()
                return self._deny(403, "ingress_denied")
            if self.command != REVERSE_ROUTES[path]:
                self._drain_reject()
                return self._deny(405, "method_not_allowed")
            if url.query or url.path != path:
                raise ValueError("Unexpected ephemeral target")
            self.close_connection = True
            if hub.demo_mode:
                self._drain_reject()
                return self._deny(409, "ephemeral_disabled_in_demo")
            if path == WORKER:
                invite = self._one("X-HyperADE-Invite")
                owner = False
                if (invite is None and getattr(srv, "ephemeral_only", False) is not True
                        and (normal := self._ingress(hub)) is not None):
                    owner = self._owner(normal, normal.is_loopback and accepts(srv.token, self._one(HEADER_TOKEN)))
                return self._send(hub.ephemeral.download(invite, str(peer), owner=owner))
            self._require_json()
            if path == EPHEMERAL_API + "connect":
                return self._send(hub.ephemeral.connect(self._body(hub.ephemeral.body_limit(path, None)), str(peer)))
            fields = (HEADER_SESSION_ID, HEADER_TIMESTAMP, MESH_NONCE, HEADER_MAC)
            headers = {key: self._one(key) for key in fields}
            # Only here, normalize the ephemeral API spelling to the mesh verifier's field.
            nonce = self._one("X-HyperADE-Nonce")
            if nonce is not None:
                if headers[MESH_NONCE] is not None:
                    raise ValueError("Duplicate ephemeral nonce")
                headers[MESH_NONCE] = nonce
            if any(not value for value in headers.values()):
                self._drain_reject()
                return self._deny(401, "invalid_session")
            if path != EPHEMERAL_API + "reply":
                return self._send(hub.ephemeral.reverse(path, headers, self._body(hub.ephemeral.body_limit(
                    path, headers[HEADER_SESSION_ID]))))
            if not srv.ephemeral_replies.acquire(blocking=False):
                self._drain_reject()
                return self._deny(429, "ephemeral_replies_busy")
            try:
                return self._send(hub.ephemeral.reverse(path, headers, self._body(hub.ephemeral.body_limit(
                    path, headers[HEADER_SESSION_ID]))))
            finally:
                srv.ephemeral_replies.release()
        except (AdapterError, ValueError):
            self._drain_reject()
            raise

    def _require_json(self):
        if self._one("Content-Type", "").partition(";")[0].strip().lower() != "application/json":
            raise AdapterError(415, "unsupported_media", "Expected application/json")

    def _open_workspace(self, body, *, epoch=None):
        if self.command != "POST":
            return self._deny(405, "method_not_allowed")
        self._require_json()
        data = object_body(body)
        if (self.path != OPEN_WORKSPACE or data.keys() != {"workspace_id", "target"}
                or not isinstance(data["workspace_id"], str) or data["target"] not in OPEN_TARGETS):
            return self._deny(400, "invalid_request")
        hub = self.server.gateway
        if epoch is not None and hub.mode_epoch() != epoch:
            raise AdapterError(403, "forbidden", "Mode changed")
        with hub.lock:
            local, floor = hub.local, hub.log.floor
        path = local.workspace_path(data["workspace_id"]) if isinstance(local, EmbeddedNode) else None
        # toggle_demo resets the event floor and bumps mode_epoch, including a round trip back to live.
        try:
            with hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                 demo_error=("forbidden", 403, "Mode changed")), hub.lock:
                if hub.demo_mode or hub.log.floor != floor:
                    raise AdapterError(403, "forbidden", "Mode changed")
                if path is None:
                    raise AdapterError(404, "not_found", "Unknown local workspace")
                try:
                    launch_workspace(data["target"], path)
                except OSError as exc:
                    raise AdapterError(503, "launch_failed", "Unable to open workspace") from exc
        except AdapterError as exc:
            if exc.code == "demo_mode_changed":
                raise AdapterError(403, "forbidden", "Mode changed") from None
            raise
        return self._send(reply({"ok": True}))

    def _verify_route(self, path, query, run, epoch):
        srv, hub = self.server, self.server.gateway
        peer = self._ingress(hub)
        node_id = run[1] if run else hub.local_id
        node = hub._node(node_id, False) if node_id == hub.local_id else None
        require_loopback_owner(peer is not None and not srv.tunnel_mode and self._direct_desktop(peer)
                               and isinstance(node, EmbeddedNode) and node is hub.local)
        if not self._owner(peer, accepts(srv.token, self._one(HEADER_TOKEN))):
            raise AdapterError(401, "authentication_required", "Authentication required")
        if self.command == "GET":
            params = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=3, errors="strict")
            if (self._length() or params.keys() - {"workspace_id", "adapter_id", "thread_id"}
                    or any(len(values) != 1 for values in params.values())):
                raise ValueError("Invalid profile query")
            body = {name: values[0] for name, values in params.items()}
        else:
            if self.path != path:
                raise ValueError("Unexpected query")
            self._require_json()
            body = object_body(self._body(_VERIFY_LIMIT))
            if not run and body.keys() - {"workspace_id", "argv", "timeout_s"}:
                raise ValueError("Unexpected profile fields")
        wid = verify.identifier(body.get("workspace_id"), 512)
        with hub.write_scope(expected_epoch=epoch, allow_demo=False):
            if run:
                return verify.run(hub, node.app, validate_adapter_id(run[2]), wid, body)
            adapter = validate_adapter_id(body["adapter_id"]) if "adapter_id" in body else None
            key = verify.thread_key(adapter, wid, body)
            profile = verify.verify_profile(hub, wid, body if self.command == "PUT" else None)
            result = dict(workspace_id=wid, profile=profile)
            if key is not None:
                result.update(verify.breaker_state(hub, key))
            return result

    def _handle(self):
        srv, hub = self.server, self.server.gateway
        tunnel = getattr(srv, "tunnel_mode", False) is True
        ephemeral_only = getattr(srv, "ephemeral_only", False) is True
        self._body_read = False
        deferred_body = False
        try:
            url = urlsplit(self.path)
            path = _request_path(url.path)
            if (url.netloc or url.scheme or not path.startswith("/") or url.fragment
                    or self._one("Transfer-Encoding") is not None):
                return self._deny(400, "invalid_request")
            content_length = self._length()
            run = _VERIFY_RUN.fullmatch(path) if self.command == VERIFY_RUN.method else None
            if run or (self.command, path) in _PROFILE_ROUTES:
                deferred_body = True
                if content_length > _VERIFY_LIMIT:
                    self._drain_reject(64 << 10)
                return self._send(reply(self._verify_route(path, url.query, run, hub.mode_epoch())))
            lan_put = self.command == "PUT" and path == _LAN_SECURITY
            if self.command in ("PUT", "PATCH", "OPTIONS") and not lan_put:
                if 0 < content_length <= max(APPROVAL_LIMIT, 16384):
                    with suppress(OSError, ValueError, DropError):
                        self._body(max(APPROVAL_LIMIT, 16384))
                return self._deny(405, "method_not_allowed")
            terminal = TERMINAL_ROUTE.fullmatch(path)
            management = path == automations.ROOT or path.startswith(automations.ROOT + "/")
            webhook = automations.WEBHOOK.fullmatch(path)
            if self.command != "POST" and not lan_put and content_length:
                if terminal or path.startswith("/api/rooms/") or management or webhook:
                    self._drain_reject()
                return self._deny(400, "invalid_request")
            if ephemeral_only:
                if path in REVERSE_ROUTES:
                    return self._ephemeral(path, url)
                self._drain_reject()
                return self._deny(403, "ingress_denied")
            if self.command not in ("GET", "HEAD", "POST", "DELETE") and not lan_put:
                self._length()
                self._drain_reject()
                return self._deny(405, "method_not_allowed")
            removal = WORKTREE_DELETE.fullmatch(url.path) if self.command == "DELETE" else None
            ssh = path == SSH_ROOT or path.startswith(SSH_ROOT + "/")
            if self.command == "DELETE" and not (
                removal or OUTBOX_DELETE.fullmatch(self.path) or _CLIP_DELETE.fullmatch(self.path)
                or ROOM_DELETE.fullmatch(url.path)
                or automations.ITEM.fullmatch(self.path)
                or (terminal and terminal[2] and not terminal[3])
                or EXTENSION_DELETE.fullmatch(self.path) or _PUSH_DELETE.fullmatch(self.path) or ssh
            ):
                return self._deny(405, "method_not_allowed")
            if not tunnel and path in REVERSE_ROUTES:
                return self._ephemeral(path, url)
            epoch = hub.mode_epoch()
            # Drain a bounded request even on a denied listener. Closing with
            # unread POST bytes can reset the socket before the client sees 403.
            git_action = GIT_ACTION_ROUTE.fullmatch(path)
            git_body = self._body(DEFAULT_MAX_JSON_BYTES) if git_action and self.command == "POST" else None
            open_body = self._body(8192) if path == OPEN_WORKSPACE else None
            ssh_body = self._body(8192) if ssh and self.command == "POST" else None
            quick_tunnel = path in (QUICK_TUNNEL, QUICK_TUNNEL + "/start", QUICK_TUNNEL + "/stop")
            ephem_exec = EPHEMERAL_EXEC_ROUTE.fullmatch(path)
            sl_match = THREAD_SECOND_LOOK.fullmatch(url.path) if self.command == "POST" else None
            qt_body = exec_body = None
            composer = composer_route(path)
            deferred_body = (quick_tunnel or ephem_exec or sl_match or composer or management or webhook) and self.command == "POST"
            export_body = self._body(1024) if self.command == "POST" and THREAD_EXPORT.fullmatch(url.path) else None
            peer = self._ingress(hub)
            if path == _LAN_SECURITY:
                deferred_body = True
                if peer is None or tunnel or not self._direct_desktop(peer):
                    self._drain_reject(SETUP_LIMIT)
                    return self._deny(403, "local_setup_only")
                if self.path != path:
                    self._drain_reject(SETUP_LIMIT)
                    return self._deny(400, "invalid_request")
            made = MADE_ROUTE.fullmatch(path)
            if made and (tunnel or peer is None or not self._primary_local(peer) or self._mobile()
                         or self._one("Authorization")):
                self._drain_reject()
                return self._deny(403, "forbidden")
            if terminal and (tunnel or srv.borrowed or srv is not hub._primary or peer is None
                             or not self._primary_local(peer) or self._mobile() or "Authorization" in self.headers):
                self._drain_reject(DEFAULT_MAX_JSON_BYTES)
                return self._deny(403, "forbidden")
            if open_body is not None and (tunnel or peer is None or not self._primary_local(peer) or self._mobile()):
                return self._deny(403, "forbidden")
            if peer is None:
                if deferred_body:
                    self._drain_reject()
                return self._deny(403, "ingress_denied")
            if path.startswith(UPDATE):
                return self._update_route(path, url, peer, epoch=epoch)
            loop = peer.is_loopback and not tunnel
            if path.startswith(ROOM_MCP):
                deferred_body = True
                if not loop or self._mobile() or "Authorization" in self.headers:
                    raise AdapterError(403, "forbidden", "Room MCP requires local loopback")
                if hub.demo_mode:
                    raise AdapterError(409, "room_disabled_in_demo", "Room MCP is disabled in demo mode")
                if srv is not hub._primary or not self._primary_local(peer):
                    raise AdapterError(403, "forbidden", "Room MCP requires the primary local listener")
                if self.command != "POST":
                    raise AdapterError(405, "method_not_allowed", "Expected POST")
                if self.path != path:
                    raise ValueError("Unexpected Room MCP path or query")
                return self._send(handle_room_mcp(
                    self, hub, path[len(ROOM_MCP):], epoch=epoch,
                    owner=accepts(srv.token, self._one(HEADER_TOKEN)),
                    on_work=lambda rid: hub.room_runner.task_updated(rid, epoch)))
            room_route = path == "/api/rooms" or path.startswith("/api/rooms/")
            if room_route:
                deferred_body = self.command == "POST"
                if (hub.demo_mode or self._mobile() or "Authorization" in self.headers
                        or "X-HyperADE-Room-Token" in self.headers
                        or (srv.borrowed and not tunnel) or (tunnel and self.command != "GET")):
                    self._drain_reject()
                    return self._deny(403, "forbidden")
            if webhook:
                # Only this literal POST can substitute provider authentication for Hub auth.
                if (self.command != "POST" or url.query or url.path != path or self.path != path
                        or self.requestline.split()[1] != path or not tunnel and not self._primary_local(peer)):
                    self._drain_reject()
                    return self._deny(403, "forbidden")
                return self._send(automations.handle_webhook(self, hub, webhook[1], tunnel=tunnel, epoch=epoch))
            is_brief_get = path == automations.BRIEF and self.command == "GET"
            if management and ((not is_brief_get and (not loop or not self._primary_local(peer))) or "Authorization" in self.headers):
                self._drain_reject()
                return self._deny(403, "forbidden")
            access = access_exp = None
            method = "GET" if self.command == "HEAD" else self.command
            if composer or FILES_ROUTE.fullmatch(path):
                bearer = re.match(r"\s*bearer(?:\s|$)", self._one("Authorization", ""), re.I)
                if bearer or (composer and not loop and (method == "POST" or path.startswith("/api/stt/"))):
                    self._drain_reject()
                    return self._deny(403, "forbidden")
            if tunnel:
                if (ssh or quick_tunnel or ephem_exec or path in _SETUP_ROUTES
                        or path.startswith(("/api/extensions/", "/api/setup/", "/api/mesh/host-node/",
                                            "/api/onboarding/cloudflare"))):
                    if deferred_body:
                        self._drain_reject()
                    return self._deny(403, "local_setup_only")
                if (sl_match or path == "/api/browser/ticket"
                        or path.startswith(("/api/ephemeral/", EPHEMERAL_API))
                        or path in REVERSE_ROUTES or path == INVITE):
                    if sl_match:
                        self._drain_reject()
                    return self._deny(403, "ingress_denied")
                access = srv.tunnel_access
                access_exp = self._tunnel_exp(access)
                if access_exp is None:
                    return self._deny(401, "authentication_required")
                if path == "/" and url.query and "ticket" in parse_qs(url.query, max_num_fields=16, keep_blank_values=True):
                    return self._deny(403, "ingress_denied")
            if method == "GET" and path == "/api/health":
                health = {"ok": True, "service": "hyperade-hub", "version": __version__,
                          "shell_protocol": 1, "demo_mode": hub.demo_mode}
                nonce = self._one(HEADER_NONCE)
                probe = loop and nonce and nonce.isascii() and len(nonce) <= 256
                if loop and not srv.borrowed and url.query in ("startup", "startup=web"):
                    with hub.lock, hub._mode_cv:
                        if probe:
                            self._startup_probe = self._startup_id()
                            health.update(startup=self._startup_probe, demo_mode=hub.demo_mode, mode_epoch=hub._mode_epoch)
                        else:
                            self._verify_startup_dir()
                result = reply(health)
                if probe:
                    result[1][HEADER_PROOF] = proof(srv.token, nonce)
                return self._send(result)
            token = loop and accepts(srv.token, self._one(HEADER_TOKEN))
            if not tunnel and method == "POST" and path == "/api/browser/ticket":
                if not token:
                    return self._deny(401, "token_required")
                if self._length():
                    return self._deny(400, "unexpected_body")
                try:
                    ticket = self._issue_ticket()
                except OverflowError:
                    return self._deny(429, "too_many_tickets")
                return self._send((200, {"Content-Type": "text/plain", "Cache-Control": "no-store"},
                                   ticket.encode("ascii")))
            if loop and self.command == "GET" and path == "/" and url.query:
                tickets = parse_qs(url.query, max_num_fields=16).get("ticket")
                if tickets:
                    session = srv.browser.claim(tickets[0]) if len(tickets) == 1 else None
                    if not session:
                        return self._deny(401, "invalid_ticket")
                    return self._send((302, {"Location": "/", "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                             "Set-Cookie": f"{COOKIE}={session}; HttpOnly; SameSite=Strict; Path=/"}, b""))
            if path == _FIREWALL and (not self._primary_local(peer) or self._one("Authorization") is not None):
                return self._deny(403, "local_setup_only")
            if path in _HANDOFF and (hub.demo_mode or self._one("Authorization", "").lower().startswith("bearer ")):
                return self._deny(403, "forbidden")
            if ((path == APPROVALS_PREFIX or path.startswith(APPROVALS_PREFIX + "/")
                 or path == "/api/inbox" or _INBOX_RESOLVE.fullmatch(path))
                    and self._one("Authorization", "").lower().split(None, 1)[:1] == ["bearer"]):
                if self.command == "POST" and 0 < content_length <= APPROVAL_LIMIT:
                    with suppress(OSError, ValueError, DropError):
                        self._body(APPROVAL_LIMIT)
                return self._deny(403, "forbidden")
            if quick_tunnel or ephem_exec or path.startswith(_PUSH):
                auth_header = self._one("Authorization", "").strip()
                if auth_header and auth_header.split(None, 1)[0].lower() == "bearer":
                    self._drain_reject()
                    return self._deny(403, "forbidden")
                if deferred_body:
                    if quick_tunnel:
                        qt_body = self._body(1024)
                    else:
                        exec_body = self._body(EXEC_REQUEST_LIMIT)
            compute = COMPUTE_ROUTE.fullmatch(path)
            candidate = None
            if (compute and path == url.path and not url.query
                    and compute[2].startswith("v1/") and self.command == COMPUTE_METHODS[compute[2]]):
                auth = self._one("Authorization", "")
                scheme, _, bearer = auth.partition(" ")
                if scheme.lower() == "bearer":
                    if not loop:
                        return self._deny(401, "authentication_required")
                    candidate = bearer
            scoped = None
            if not tunnel and not loop and hub.ingress == "cloudflare-access":
                access = hub.access
                access_exp = access.verify_exp(self._one("Cf-Access-Jwt-Assertion"))
                if access_exp is None:
                    if sl_match:
                        self._drain_reject()
                    return self._deny(401, "authentication_required")
            elif not tunnel and not self._owner(peer, token):
                # Only a literal, query-free POST on normal loopback ingress can use provider auth.
                if (loop and method == "POST" and self.path == "/api/ext/bot-bridge/inbound"
                        and self.requestline.split()[1] == self.path):
                    registry = hub.extensions
                    if hub.demo_mode or not registry.accepts_bot_inbound():
                        return self._deny(403, "forbidden")
                    body = self._body(registry.request_limit("bot-bridge", "inbound"))
                    with hub.write_scope(expected_epoch=epoch, allow_demo=False):
                        if hub.extensions is not registry:
                            return self._deny(403, "forbidden")
                        return self._send(registry.dispatch("bot-bridge", "POST", "inbound", {}, self.headers, body))
                if candidate is None or not hub.ephemeral.accepts_compute_token(compute[1], candidate):
                    if sl_match or composer or terminal or room_route or management or path == _LAN_SECURITY:
                        self._drain_reject()
                    return self._deny(401, "authentication_required")
                scoped = candidate
            if room_route:
                return self._send(handle_rooms(self, hub, path, url, epoch=epoch,
                                               owner_on_loopback=loop and scoped is None and self._direct_desktop(peer)))
            if management:
                return self._send(automations.handle_management(self, hub, path, url, scoped=scoped, epoch=epoch))
            if made:
                if not loop or scoped is not None or self._mobile():
                    self._drain_reject()
                    return self._deny(403, "forbidden")
                if url.query:
                    self._drain_reject()
                    return self._deny(400, "invalid_request")
                return self._send(handle_made(self, hub, made, epoch=epoch))
            if terminal:
                if scoped is not None or (node := hub.terminal_node(terminal[1])) is None:
                    self._drain_reject(DEFAULT_MAX_JSON_BYTES)
                    return self._deny(403, "forbidden")
                if self.command == "POST":
                    self._require_json()
                body = self._body(32768 if terminal[3] == "input" else 4096)
                result = hub.terminal_request(node, terminal, self.command, url.query, body, epoch, srv)
                if self.command != "GET":
                    return self._send(result)
                self.close_connection = True
                with suppress(OSError):
                    self.connection.settimeout(2)
                    self.send_response(200)
                    for key, value in TERMINAL_HEADERS.items():
                        self.send_header(key, value)
                    self.end_headers()
                    self.wfile.writelines(result)
                return
            if open_body is not None:
                return self._open_workspace(open_body, epoch=epoch)
            restore = method == "POST" and url.path.endswith("/restore") and CHECKPOINT_ROUTE.fullmatch(url.path)
            if git_action and hub.demo_mode:
                return self._deny(403, "git_actions_disabled_in_demo")
            if git_action and (not loop or scoped is not None or not self._primary_local(peer) or self._mobile()):
                return self._deny(403, "git_actions_local_only")
            if git_body is not None:
                self._require_json()
                object_body(git_body)
            if restore or (removal and extension_query(url.query).get("force") == "1"):
                if not loop or (removal and removal[1] != hub.local_id) or not self._primary_local(peer) or self._mobile():
                    return self._deny(403, "checkpoint_restore_local_only" if restore else "worktree_force_local_only")
            if path in _SETUP_ROUTES:
                return self._setup_route(method, path, url, loop and scoped is None, epoch=epoch)
            if path.startswith("/api/extensions/"):
                if not loop or scoped is not None:
                    return self._deny(403, "local_setup_only")
                if hub.demo_mode:
                    self._drain_reject()
                    return self._deny(409, "extensions_disabled_in_demo")
                if url.query or path != url.path:
                    return self._deny(400, "invalid_request")
                if self._length():
                    self._require_json()
                payload = object_body(self._body(SETUP_LIMIT) or b"{}") if method == "POST" else None
                scope = (hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                         demo_error=("extensions_disabled_in_demo", 409, "Extensions are disabled in demo mode"))
                         if self.command != "GET" else nullcontext())
                with scope:
                    return self._send(manage_extension(hub, self.command, path, payload))
            if ssh:
                if not loop or scoped is not None:
                    return self._deny(403, "local_setup_only")
                if hub.demo_mode:
                    self._drain_reject()
                    return self._deny(409, "setup_disabled_in_demo")
                if not self._primary_local(peer):
                    return self._deny(403, "local_setup_only")
                if url.path != path:
                    return self._deny(400, "invalid_request")
                if ssh_body:
                    self._require_json()
                payload = object_body(ssh_body or b"{}")
                scope = (hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                         demo_error=("setup_disabled_in_demo", 409, "SSH management is disabled in demo mode"))
                         if self.command != "GET" else nullcontext())
                with scope:
                    return self._send(hub.ssh_nodes.route(self.command, path, url.query, payload))
            if quick_tunnel:
                if not loop or scoped is not None:
                    return self._deny(403, "local_setup_only")
                if hub.demo_mode:
                    return self._deny(409, "ephemeral_disabled_in_demo")
                if not self._primary_local(peer) or self._mobile():
                    return self._deny(403, "local_setup_only")
                if url.path != path or url.query:
                    return self._deny(400, "invalid_request")
                if path == QUICK_TUNNEL:
                    if self.command != "GET":
                        return self._deny(405, "method_not_allowed")
                    return self._send(reply(hub.ephemeral.quick_tunnel_status()))
                if self.command != "POST":
                    return self._deny(405, "method_not_allowed")
                if qt_body:
                    self._require_json()
                if object_body(qt_body or b"{}"):
                    return self._deny(400, "invalid_request")
                if path.endswith("/start"):
                    result = hub.ephemeral.start_quick_tunnel(expected_epoch=epoch)
                else:
                    with hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                         demo_error=("ephemeral_disabled_in_demo", 409, "Ephemeral is disabled in demo mode")):
                        result = hub.ephemeral.stop_quick_tunnel()
                return self._send(reply(result))
            if ephem_exec:
                if not loop or scoped is not None:
                    return self._deny(403, "local_setup_only")
                if hub.demo_mode:
                    return self._deny(409, "ephemeral_disabled_in_demo")
                if not self._primary_local(peer) or self._mobile():
                    return self._deny(403, "local_setup_only")
                if self.command != "POST":
                    return self._deny(405, "method_not_allowed")
                if url.path != path or url.query:
                    return self._deny(400, "invalid_request")
                self._require_json()
                with hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                     demo_error=("ephemeral_disabled_in_demo", 409, "Ephemeral is disabled in demo mode")):
                    return self._send(hub.ephemeral.exec_command(ephem_exec[1], exec_body))
            if share := OUTBOX_NOTIFY.fullmatch(path):
                if hub.demo_mode:
                    self._drain_reject()
                    return self._deny(403, "outbox_disabled_in_demo")
                if not loop or scoped is not None or not self._primary_local(peer) or self._mobile():
                    return self._deny(403, "drop_notify_local_only")
                if method != "POST":
                    return self._deny(405, "method_not_allowed")
                if self._length():
                    self._require_json()
                if self.path != path or object_body(self._body(1024) or b"{}"):
                    return self._deny(400, "invalid_request")
                with hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                     demo_error=("outbox_disabled_in_demo", 403, "Outbox is disabled in demo mode")):
                    return self._send(hub.notify_drop_share(*share.groups()))
            if re.fullmatch(r"/api/nodes/[a-z0-9][a-z0-9_-]{0,31}" + AGENT_MANAGEMENT.pattern, path):
                if hub.demo_mode and not tunnel:
                    self._drain_reject()
                    return self._deny(409, "setup_disabled_in_demo")
                if not loop or scoped is not None:
                    return self._deny(403, "local_setup_only")
            desktop_route = (path in ("/api/events", "/api/mesh/state")
                             or path.endswith("/drop/outbox/share") or path.startswith("/api/ext/"))
            slots = srv._sse_slots if self.command == "GET" and path == "/api/events" else None
            if slots is not None and not slots.acquire(blocking=False):
                return self._deny(503, "event_stream_limit")
            owner = loop and scoped is None
            if owner and (_INBOX_RESOLVE.fullmatch(path) or path.endswith("/approve")
                          or path.startswith(APPROVALS_PREFIX + "/") and path.endswith("/respond")):
                owner = self._direct_desktop(peer)
            try:
                turn = method == FULL_ACCESS_TURN.method and path.endswith(FULL_ACCESS_TURN.path)
                direct = ((turn or path == "/api/mesh/state" or not path.startswith("/api"))
                          and loop and scoped is None and self._direct_desktop(peer))
                return self._dispatch(method, path, url, scoped=scoped, owner_on_loopback=owner,
                                      direct_loopback_owner=direct,
                                      git_body=git_body, export_body=export_body, sl_match=sl_match, epoch=epoch,
                                      local_desktop=desktop_route and loop and scoped is None and self._primary_local(peer),
                                      access_exp=access_exp, access_clock=access.clock if access is not None else None)
            finally:
                if slots is not None:
                    slots.release()
        except CursorReset:
            return self._deny(409, "event_cursor_out_of_window")
        except (AdapterError, DropError, HandoffError) as exc:
            if deferred_body:
                self._drain_reject()
            return self._deny(exc.status, getattr(exc, "code", "invalid_drop"))
        except (ValueError, ParseError, CookieError):
            if deferred_body:
                self._drain_reject()
            return self._deny(400, "invalid_request")
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except (OSError, http.client.HTTPException):
            self._deny(502, "request_failed")

    def _setup_route(self, method, path, url, owner_on_loopback, *, epoch=None):
        hub = self.server.gateway
        if not owner_on_loopback:
            return self._deny(403, "local_setup_only")
        lan_write = path == _LAN_SECURITY and method in ("PUT", "POST")
        if self.command == "HEAD" or (method != _SETUP_ROUTES[path] and not lan_write):
            return self._deny(405, "method_not_allowed")
        if url.query or url.path != path:
            return self._deny(400, "invalid_request")
        try:
            if method == "GET":
                if path == "/api/onboarding/cloudflare":
                    result = hub.cloudflare_state()
                elif path == _FIREWALL:
                    result = hub.setup_firewall(epoch)
                elif path == _LAN_SECURITY:
                    with hub.write_scope(expected_epoch=epoch):
                        result = hub.lan_security()
                else:
                    result = hub.setup_state() if path == "/api/setup/state" else hub.host_node_state()
            else:
                if self._length():
                    self._require_json()
                payload = object_body(self._body(SETUP_LIMIT) or b"{}")
                with hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                     demo_error=("setup_disabled_in_demo", 409, "示范模式不修改本机配置。")):
                    if path == _LAN_SECURITY:
                        result = hub.set_lan_security(payload)
                    elif path == "/api/setup/rescan":
                        if payload:
                            raise ValueError("Unexpected rescan payload")
                        result = hub.setup_rescan()
                    elif path == "/api/setup/custom-acp":
                        result = hub.setup_custom_acp(payload)
                    elif path == "/api/setup/ext-dirs":
                        result = hub.setup_ext_dirs(payload)
                    elif path == "/api/onboarding/mobile-access":
                        result = hub.mobile_access(payload)
                    elif path.startswith("/api/onboarding/cloudflare/"):
                        action = path.rsplit("/", 1)[1]
                        result = {"config": hub.cloudflare_save_config, "toggle": hub.cloudflare_toggle,
                                  "rescan": hub.cloudflare_rescan}[action](payload)
                    else:
                        result = hub.host_node_action(path.rsplit("/", 1)[1], payload)
        except AdapterError as exc:
            if path == _LAN_SECURITY:
                self._drain_reject(SETUP_LIMIT)
            self.close_connection = True
            return self._send(reply({"error": exc.code, "message": exc.message}, exc.status))
        except ValueError:
            self.close_connection = True
            return self._send(reply({"error": "invalid_setup", "message": "本机设置格式不正确。"}, 400))
        return self._send(reply(result))

    def _webpush(self, method, path, url, scoped, epoch):
        hub = self.server.gateway
        deletion = _PUSH_DELETE.fullmatch(path)
        expected = "DELETE" if deletion else {_PUSH + "key": "GET", _PUSH + "subscribe": "POST"}.get(path)
        if scoped is not None:
            self._drain_reject()
            return self._deny(403, "forbidden")
        if hub.demo_mode:
            self._drain_reject()
            return self._deny(409, "notify_disabled_in_demo")
        if url.query or url.path != path:
            self._drain_reject()
            return self._deny(400, "invalid_request")
        if method != expected:
            self._drain_reject()
            return self._deny(405, "method_not_allowed") if expected else self._deny(404, "not_found")
        try:
            if not webpush.is_available():
                raise webpush.CryptoUnavailableError()
            if method == "POST":
                if self._length() > 4096:
                    self._drain_reject()
                    return self._deny(413, "payload_too_large")
                self._require_json()
                payload = object_body(self._body(4096))
            with hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                 demo_error=("notify_disabled_in_demo", 409, "Notifications are disabled in demo mode")):
                store = hub.notify_store
                if method == "GET":
                    result = reply({"public_key": store.push_key()})
                elif method == "POST":
                    result = reply({"subscription_id": store.subscribe_push(payload)}, 201)
                elif store.unsubscribe_push(deletion[1]):
                    result = reply({"ok": True})
                else:
                    return self._deny(404, "not_found")
        except webpush.CryptoUnavailableError:
            self._drain_reject()
            return self._deny(501, "optional_crypto_required")
        except (sqlite3.Error, OSError):
            return self._deny(503, "notify_unavailable")
        return self._send(result)

    def _dispatch(self, method, path, url, *, scoped=None, owner_on_loopback=False, local_desktop=False, git_body=None,
                  export_body=None, sl_match=None, access_exp=None, access_clock=None, epoch=None, direct_loopback_owner=False):
        hub = self.server.gateway
        if self.command == "HEAD" and path.startswith("/api/") and path != "/api/health":
            return self._deny(405, "method_not_allowed")
        if scoped is not None and (path == "/api/inbox" or _INBOX_RESOLVE.fullmatch(path)):
            self._drain_reject()
            return self._deny(403, "forbidden")
        if composer_route(path):
            return self._send(handle_composer_route(self, hub, method, path, url, owner_on_loopback, scoped, epoch))
        if scoped is not None and FILES_ROUTE.fullmatch(path):
            return self._deny(403, "forbidden")
        if path.startswith(_PUSH):
            return self._webpush(method, path, url, scoped, epoch)
        if path == APPROVALS_PREFIX or path.startswith(APPROVALS_PREFIX + "/"):
            result = handle_approval_route(self, hub, method, path, url,
                                           owner_on_loopback=owner_on_loopback, scoped=scoped, epoch=epoch)
            try:
                return self._send(result)
            except OSError:
                if method == "POST" and path == APPROVALS_PREFIX and result[0] == 201:
                    with suppress(AdapterError, ValueError):
                        created_id = object_body(result[2]).get("id")
                        if isinstance(created_id, str):
                            hub.approvals.cancel(created_id)
                raise
        if path.startswith("/api/compute/"):
            match = COMPUTE_ROUTE.fullmatch(path)
            if not match or method != COMPUTE_METHODS[match[2]] or url.query or url.path != path:
                return self._deny(404, "not_found")
            if method == "POST":
                self._require_json()
            raw = self._body(CHAT_LIMIT if match[2] == "v1/chat/completions" else 16384) if method == "POST" else b""
            scope = hub.write_scope(expected_epoch=epoch, allow_demo=True) if method == "POST" else nullcontext()
            with scope:
                return self._send(hub.ephemeral.compute(match[1], match[2], raw, bearer=scoped))
        if path == INVITE and method == "POST":
            if url.query or url.path != path:
                return self._deny(400, "invalid_request")
            if self._length():
                self._require_json()
            payload = object_body(self._body(16384) or b"{}")
            with hub.write_scope(expected_epoch=epoch, allow_demo=True):
                return self._send(hub.ephemeral.invite(payload))
        parts = path.split("/", 5)
        node_extension = len(parts) >= 5 and parts[1:3] == ["api", "nodes"] and parts[4] == "ext"
        if path.startswith(("/api/ext/", "/api/ext-assets/")) or node_extension:
            if hub.demo_mode:
                self._drain_reject()
            hub.require_live_extensions()
        if method == "GET":
            if path == "/api/events":
                seq = parse_qs(url.query, keep_blank_values=True, max_num_fields=16).get("since", [])
                last = self._one("Last-Event-ID")
                cursors = seq + ([last] if seq and last else [])
                if len(seq) > 1 or any(not re.fullmatch(r"[0-9]{1,20}", x) for x in cursors):
                    raise ValueError("Invalid event cursor")
                expiry = {} if access_exp is None else {"deadline": access_exp, "clock": access_clock}
                stream = hub.log.read(max(map(int, cursors), default=None),
                                      self.server.listener_closed if self.server.borrowed else hub.closed,
                                      allow_local=local_desktop, **expiry)
                self.close_connection = True
                self.send_response(200)
                for k, v in {"Content-Type": SSE, "Cache-Control": "no-store", "Connection": "close",
                             "X-Accel-Buffering": "no"}.items():
                    self.send_header(k, v)
                self.end_headers()
                try:
                    for frame in stream:
                        if access_exp is not None:
                            remaining = access_exp - access_clock()
                            if remaining <= 0:
                                break
                            self.connection.settimeout(min(self.timeout, remaining))
                        self.wfile.write(frame)
                        self.wfile.flush()
                except OSError:
                    pass
                return
            if path == "/api/mesh/state":
                return self._send(reply(dict(hub.state(), local_setup=owner_on_loopback and not hub.demo_mode,
                                             can_full_access=direct_loopback_owner and isinstance(hub.local, EmbeddedNode),
                                             can_open_workspace=local_desktop and isinstance(hub.local, EmbeddedNode)
                                             and not self._mobile(),
                                             can_check_update=local_desktop)))
            if path == "/api/tasks":
                return self._send(reply(hub.list_tasks(extension_query(url.query))))
            if path == "/api/tasks/digest":
                if url.query:
                    return self._deny(400, "invalid_request")
                return self._send(reply(hub.task_digest(expected_epoch=epoch)))
            if path == "/api/inbox":
                return self._send(reply(hub.list_inbox(extension_query(url.query))))
            if path == "/api/search":
                return self._send(reply(hub.search(extension_query(url.query))))
            if path == "/api/extensions":
                return self._send(reply(extension_listing(hub)))
            if path.startswith("/api/ext-assets/"):
                ext_id, sep, relative = path[len("/api/ext-assets/"):].partition("/")
                if not sep:
                    return self._deny(404, "not_found")
                return self._send(hub.extensions.asset(ext_id, relative, self._one("Accept-Encoding", "")))
            if path == "/api/mesh/discover":
                return self._send(reply(hub.discover_nodes()))
            if path == "/api/theme":
                return self._send(reply(hub.theme_store.preferences()))
            if path == "/api/notify/config" and not url.query:
                return self._send(reply(hub.notify_store.public_config()))
            if path == "/api/onboarding/qr":
                args = extension_query(url.query)
                if args.keys() - {"host"}:
                    raise ValueError("Expected optional host")
                return self._send(reply(hub.onboarding_qr(args.get("host"))))
            if path.startswith("/theme-custom/"):
                return self._send(serve_theme(hub.theme, path[len("/theme-custom/"):]))
            if path.startswith(("/drop/", "/outbox/")):
                return self._deny(404, "not_found")
            if not path.startswith("/api"):
                return self._send(hub.assets.get(path, self.headers, allow_loopback_preview=direct_loopback_owner))
        if path.startswith("/api/ext/"):
            ext_id, sep, relative = path[len("/api/ext/"):].partition("/")
            if not sep:
                return self._deny(404, "not_found")
            registry = hub.extensions
            body = self._body(registry.request_limit(ext_id, relative)) if method == "POST" else None
            scope = (hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                     demo_error=("extensions_disabled_in_demo", 409, "Extensions are disabled in demo mode"))
                     if method == "POST" else nullcontext())
            with scope:
                hub.require_live_extensions()
                return self._send(hub.extensions.dispatch(
                    ext_id, method, relative, extension_query(url.query), self.headers, body,
                    direct_loopback_owner=bool(owner_on_loopback and local_desktop and scoped is None)))
        if method == "POST" and (inbox_match := _INBOX_RESOLVE.fullmatch(path)):
            if url.query or url.path != path:
                return self._deny(400, "invalid_request")
            self._require_json()
            payload = object_body(self._body(16384))
            return self._send(hub.resolve_inbox_request(inbox_match[1], payload, expected_epoch=epoch,
                                                        owner_on_loopback=owner_on_loopback))
        if method == "POST" and path == "/api/theme":
            payload = object_body(self._body(DEFAULT_MAX_JSON_BYTES))
            with hub.write_scope(expected_epoch=epoch, allow_demo=True):
                return self._send(reply(hub.theme_store.preferences(payload)))
        if method == "POST" and path in ("/api/notify/config", "/api/notify/test"):
            if hub.demo_mode:
                self._drain_reject()
                return self._deny(409, "notify_disabled_in_demo")
            if url.query:
                raise ValueError("Unexpected notification query")
            raw = self._body(NOTIFY_LIMIT)
            with hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                 demo_error=("notify_disabled_in_demo", 409, "Notifications are disabled in demo mode")):
                if path.endswith("/config"):
                    return self._send(reply(hub.notify_store.update(object_body(raw))))
                args = object_body(raw or b"{}")
                if args.keys() - {"channel_id"} or "channel_id" in args and not isinstance(args["channel_id"], str):
                    raise ValueError("Expected optional channel_id")
                return self._send(reply(hub.notify_store.test_send(args.get("channel_id"))))
        if path == CLIPS or (method == "DELETE" and path.startswith(CLIPS + "/")):
            if url.query or url.path != path:
                return self._deny(404, "not_found")
            payload = None
            if method == "POST":
                self._require_json()
                payload = object_body(self._body(DEFAULT_MAX_JSON_BYTES))
            scope = (hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                     demo_error=("clips_disabled_in_demo", 403, "Clips are disabled in demo mode"))
                     if method != "GET" else nullcontext())
            with scope:
                return self._send(hub.drop_clips(method, path[len(CLIPS) + 1:], payload))
        if sl_match:
            if scoped is not None or hub.demo_mode or self._one("Authorization", "").lower().startswith("bearer "):
                self._drain_reject()
                return self._deny(403, "forbidden")
            if url.query:
                raise ValueError("Unexpected second-look query")
            raw = self._body(SECOND_LOOK_LIMIT)
            self._require_json()
            return self._send(hub.second_look(*sl_match.groups(), raw, expected_epoch=epoch))
        if method == "POST" and path in _HANDOFF:
            if scoped is not None or hub.demo_mode:
                self._drain_reject()
                return self._deny(403, "forbidden")
            if url.query or url.path != path:
                raise ValueError("Unexpected handoff target")
            action = _HANDOFF[path]
            raw = self._body(HANDOFF_LIMITS[action])
            self._require_json()
            args = decode_handoff_request(action, raw, hub=True)
            node_id = args.pop("node_id" if action == "prepare" else "target_node_id")
            headers = {"Content-Type": "application/json"}
            with hub.handoff_scope(node_id, args["adapter_id"], expected_epoch=epoch) as (node, node_gen, event_gen):
                if action == "prepare":
                    headers[HANDOFF_ORIGIN_HEADER] = "1"
                elif not args.get("use_worktree", True):
                    handoff = args["handoff"]
                    if not hub.verify_handoff_origin(
                        handoff["handoff_id"], node_id, node_gen, args["workspace_id"],
                        repo_ref=handoff["repo_ref"], patch_sha256=handoff["patch_sha256"],
                    ):
                        raise HandoffError(409, "worktree_isolation_required",
                                           "Isolated worktree is required unless same-workspace reuse is verified")
                body = encode_json(args)
                headers["Content-Length"] = str(len(body))
                origin = None
                try:
                    result = node.request(method, PREFIX + "/handoff/" + action, headers, body)
                    if action == "prepare" and result[0] == 200:
                        try:
                            data, source_ws, root_hash = decode_prepared_handoff(result[2])
                            data["provenance"] = hub.handoff_provenance(node_id, event_gen, args, root_hash, data)
                            result = reply(data, 200)
                            if len(result[2]) > MAX_HANDOFF_RESPONSE_BYTES:
                                raise ValueError("Node handoff exceeds response limit even without evidence")
                            if isinstance(source_ws, str) and source_ws:
                                origin = data["handoff"], source_ws
                        except ValueError:
                            raise AdapterError(502, "invalid_node_response", "Invalid handoff") from None
                finally:
                    if action == "prepare":
                        hub.finish_handoff_prepare(node_id, node, node_gen, event_gen, origin)
            return self._send(result)
        if method == "POST" and path == "/api/drop/handoff":
            if url.query:
                raise ValueError("Unexpected Drop handoff query")
            args = object_body(self._body(DEFAULT_MAX_JSON_BYTES))
            slots = self.server.drop_spools
            if not slots.acquire(blocking=False):
                raise AdapterError(429, "too_many_uploads", "Drop handoff workers are busy")
            try:
                return self._send(hub.drop_handoff(args, expected_epoch=epoch))
            finally:
                slots.release()
        if method == "POST" and path == "/api/theme/upload":
            mime = self._one("Content-Type", "")
            if mime not in THEME_TYPES.values():
                return self._deny(415, "unsupported_media")
            name = unquote(self._one("X-HyperADE-Filename", ""), errors="strict")
            upload = (name, mime, self._body(THEME_LIMIT), self._one("X-HyperADE-Theme-Kind"),
                      self._one("X-HyperADE-Node-Id"), self._one("X-HyperADE-Theme-Preset"))
            with hub.write_scope(expected_epoch=epoch, allow_demo=True):
                return self._send(reply(hub.theme_store.upload(*upload), 201))
        if method == "POST" and path == "/api/demo/toggle":
            args = object_body(self._body(DEFAULT_MAX_JSON_BYTES))
            if type(args.get("enabled")) is not bool:
                raise ValueError("Expected enabled boolean")
            hub.toggle_demo(args["enabled"])
            return self._send(reply({"enabled": args["enabled"]}))
        if method == "POST" and path == "/api/mesh/pair":
            payload = object_body(self._body(DEFAULT_MAX_JSON_BYTES))
            with hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                 demo_error=("pairing_disabled_in_demo", 409, "Pairing is disabled in demo mode")):
                return self._send(hub.pair_node(payload, owner_on_loopback=owner_on_loopback))
        if method == "POST" and path == "/api/mesh/unpair" and not url.query:
            args = object_body(self._body(DEFAULT_MAX_JSON_BYTES))
            if args.keys() != {"node_id"}:
                raise ValueError("Expected node_id")
            with hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                 demo_error=("pairing_disabled_in_demo", 409, "Pairing is disabled in demo mode")):
                return self._send(hub.unpair_node(args["node_id"]))
        floor = hub.log.floor
        export = None
        if export_body is not None:
            self._require_json()
            export = object_body(export_body)
            if (url.query or export.keys() - {"format", "redact"} or export.get("format") not in ("markdown", "html")
                    or type(export.get("redact", True)) is not bool):
                raise ValueError("Invalid export options")
            node, target = hub.route_node("GET", url.path.removesuffix("/export"), "")
        else:
            node, target = hub.route_node(method, url.path, url.query)
        if node is None:
            return self._deny(404, "not_found")
        if isinstance(node, DemoNode) and FILES_ROUTE.fullmatch(path):
            return self._send(reply({"files": [], "truncated": False}))
        try:
            if export:
                return self._export(parts[3], node, target, **export)
            result = self._forward(parts[3], node, method, target, local_desktop=local_desktop,
                                   direct_loopback_owner=direct_loopback_owner,
                                   git_body=git_body, epoch=epoch, owner_on_loopback=owner_on_loopback)
        except (OSError, http.client.HTTPException):
            return self._deny(502, "node_transport_failed")
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            if isinstance(node, RemoteNode):
                return self._deny(502, "invalid_node_response")
            raise ValueError("Invalid node request") from exc
        if target.startswith(PREFIX + "/drop/outbox/") and 200 <= result[0] < 300:
            hub.log.add({"type": "drop.outbox_updated", "ts": utc_now(), "node_id": parts[3],
                         "adapter_id": "system", "payload": {}}, floor=floor)
        return self._send(result)

    def _export(self, node_id, node, target, format, redact=True):
        result, detail = self.server.gateway.read_agent(node_id, node, target)
        if result[0] != 200:
            return self._send(result)
        if detail is None:
            return self._deny(502, "invalid_node_response")
        content = export_thread(detail, format, redact).encode()
        suffix = "md" if format == "markdown" else "html"
        self._send((200, {"Content-Type": f"text/{format}; charset=utf-8", "Cache-Control": "no-store",
                          "Content-Disposition": f'attachment; filename="thread.{suffix}"',
                          "X-Content-Type-Options": "nosniff"}, content))

    def _forward(self, node_id, node, method, target, *, local_desktop=False, git_body=None, epoch=None,
                 owner_on_loopback=False, direct_loopback_owner=False):
        hub = self.server.gateway
        is_write = method != "GET"
        allow_demo = isinstance(node, DemoNode)
        headers = {key: val for key in ("Content-Length", "Content-Type", "X-HyperADE-Media-Name", HEADER_SESSION, HEADER_OFFSET)
                   if (val := self._one(key)) is not None}
        path, separator, query = target.partition("?")
        if method == "GET" and re.fullmatch(PREFIX + r"/agents/[^/]+/(workspaces|threads(?:/[^/]+)?)", path):
            result, _ = hub.read_agent(node_id, node, target)
            return result
        if git_body is not None:
            with hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                 demo_error=("git_actions_disabled_in_demo", 403, "Demo Git actions are disabled")):
                hub._ensure_node(node_id, node)
                return node.request(method, target, headers, git_body)
        if path.startswith(PREFIX + "/drop/download/") and (byte_range := self._one("Range")) is not None:
            headers["Range"] = byte_range
        if path == PREFIX + "/drop/outbox/share":
            self._require_json()
            body = self._body(DEFAULT_MAX_JSON_BYTES)
            if hub.demo_mode:
                raise DropError(403, "Outbox is disabled in demo mode")
            if not isinstance(node, EmbeddedNode) and object_body(body).get("source") == "drop":
                raise DropError(403, "Local desktop session required")
            with hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                 demo_error=("outbox_disabled_in_demo", 403, "Outbox is disabled in demo mode")):
                hub._ensure_node(node_id, node)
                if isinstance(node, EmbeddedNode):
                    return node.request(method, target, headers, body, allow_drop_share=local_desktop and not self._mobile())
                return node.request(method, target, headers, body)
        if AGENT_MANAGEMENT.fullmatch(path.removeprefix(PREFIX)):
            if method == "POST" and self._length():
                self._require_json()
            body = self._body(SETUP_LIMIT) if method == "POST" else None
            scope = (hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                     demo_error=("setup_disabled_in_demo", 409, "示范模式不执行 Agent 管理"))
                     if is_write else nullcontext())
            try:
                with scope, hub.agent_setup_scope():
                    if is_write:
                        hub._ensure_node(node_id, node)
                    result = node.request(method, target, headers, body)
            except AdapterError as exc:
                return reply({"error": exc.code, "message": exc.message}, exc.status)
            if method == "POST" and 200 <= result[0] < 300:
                if isinstance(node, RemoteNode):
                    try:
                        node.refresh_adapters()
                    except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
                        node.schedule_adapters(force=True, changed=hub._mesh_changed)
                hub._mesh_changed()
            return result
        if path.startswith(PREFIX + "/ext/"):
            headers = {key: self._one(key) for key in node_extension_headers(self.headers)}
            body = self._body(DEFAULT_MAX_JSON_BYTES) if method == "POST" else None
            scope = (hub.write_scope(expected_epoch=epoch, allow_demo=False,
                                     demo_error=("extensions_disabled_in_demo", 409, "Extensions are disabled in demo mode"))
                     if is_write else nullcontext())
            with scope:
                hub.require_live_extensions()
                if is_write:
                    hub._ensure_node(node_id, node)
                return node.request(method, target, headers, body)
        if path != PREFIX + "/drop/chunk":
            limit = DEFAULT_MAX_JSON_BYTES
            if path == PREFIX + "/media":
                limit = MEDIA_LIMIT
            body = self._body(limit) if method == "POST" else None
            if (method == "POST" and path.startswith(PREFIX + "/agents/")
                    and path.endswith(("/turns", "/steer", "/stop", "/approve"))):
                reject_room_fields(self.headers)
                if separator:
                    raise AdapterError(400, "invalid_request", "Unexpected turn query")
                if path.endswith("/stop") and body:
                    reject_room_fields(object_body(body))
            if method == "POST" and re.fullmatch(PREFIX + r"/agents/[^/]+/(turns|threads/[^/]+/(approve|steer))", target):
                return hub.task_request(node_id, node, target, headers, body, expected_epoch=epoch,
                                        owner_on_loopback=owner_on_loopback,
                                        direct_loopback_owner=direct_loopback_owner)
            if is_write:
                with hub.write_scope(expected_epoch=epoch, allow_demo=allow_demo):
                    hub._ensure_node(node_id, node)
                    if path.startswith(PREFIX + "/agents/") and "/worktrees/" in path and (
                            method == "DELETE" or path.endswith("/worktrees/prune")):
                        task = path.rsplit("/", 1)[1] if method == "DELETE" else None
                        args = extension_query(query) if task else object_body(body)
                        source = node, path.split("/")[-3], args.get("workspace_id", "")
                        with hub.room_runner.worktree_claim(node_id, task, deleting_from=source):
                            return node.request(method, target, headers, body)
                    return node.request(method, target, headers, body)
            return node.request(method, target, headers, body)
        if separator:
            raise AdapterError(400, "invalid_request", "Unexpected drop chunk query")
        session_id, offset, length = chunk_args(headers)
        if isinstance(node, EphemeralNode):
            if length > CHUNK_LIMIT:
                raise DropError(413, "Chunk exceeds ephemeral limit")
            declared = self._one("X-HyperADE-Content-SHA256")
            if declared is not None:
                if not re.fullmatch(r"[0-9a-f]{64}", declared):
                    raise ValueError("Invalid chunk digest")
                headers["X-HyperADE-Content-SHA256"] = declared
        source = ChunkInput(self.rfile, self.connection, length)
        if not isinstance(node, (RemoteNode, EphemeralNode)):
            with hub.write_scope(expected_epoch=epoch, allow_demo=allow_demo):
                hub._ensure_node(node_id, node)
                result = node.request(method, target, headers, source)
            if source.remaining:
                self.close_connection = True
            return result
        slots = self.server.drop_spools
        if not slots.acquire(blocking=False):
            raise AdapterError(429, "too_many_uploads", "Remote Drop workers are busy")
        try:
            return self._spool_chunk(node, method, target, headers, source, session_id, offset, length,
                                     hub=hub, node_id=node_id, epoch=epoch, allow_demo=allow_demo)
        finally:
            slots.release()

    @staticmethod
    def _spool_chunk(node, method, target, headers, source, session_id, offset, length,
                     *, hub=None, node_id=None, epoch=None, allow_demo=False):
        with SpooledTemporaryFile(max_size=(8 << 20) + (64 << 10)) as stream:
            digest = hashlib.sha256()
            while source.remaining:
                block = source.read()
                stream.write(block)
                digest.update(block)
            content_hash = digest.hexdigest()
            if (isinstance(node, EphemeralNode) and "X-HyperADE-Content-SHA256" in headers
                    and not hmac.compare_digest(headers["X-HyperADE-Content-SHA256"], content_hash)):
                raise DropError(400, "Chunk digest does not match")
            headers["X-HyperADE-Content-SHA256"] = content_hash
            metadata = encode_json({"session_id": session_id, "offset": offset, "length": length,
                                    "content_sha256": content_hash})
            scope = hub.write_scope(expected_epoch=epoch, allow_demo=allow_demo) if hub is not None else nullcontext()
            with scope:
                if hub is not None:
                    hub._ensure_node(node_id, node)
                return node.request(method, target, headers, stream,
                                    binding={"metadata_sha256": hashlib.sha256(metadata).hexdigest()})

    do_GET = do_HEAD = do_POST = do_DELETE = do_PUT = do_PATCH = do_OPTIONS = _handle
