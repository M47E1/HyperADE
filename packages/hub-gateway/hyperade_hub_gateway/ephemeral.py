"""In-memory invitations, reverse tasks, and leased compute nodes."""

import base64
import hashlib
import hmac
import ipaddress
import logging
import math
import os
import re
import secrets
import shlex
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from threading import Condition, Event, Thread
from urllib.parse import urlencode

from hyperade_adapter_base import AdapterError
from hyperade_ephemeral_worker import worker_source_bytes
from hyperade_ephemeral_worker.worker import (
    API, CHAT_LIMIT, CHUNK_LIMIT, DROP_HEADERS, EXEC_REQUEST_LIMIT, EXEC_RESPONSE_LIMIT, MEDIA_LIMIT,
    RESPONSE_LIMIT, compute_content_type, endpoint_parts, validate_exec_request,
)
from hyperade_mesh_auth import (
    HEADER_SESSION_ID, ClientHello, SessionAcceptor, SessionMacVerifier, SessionStore,
    format_public_key, parse_public_key,
)
from hyperade_protocol import decode_json, encode_json, validate_node_id
from hyperade_protocol.listeners import start_listener, stop_listener

from .cloudflare_tunnel import QuickTunnel
from .remote import PREFIX, drop_media_name, reply, snapshot_compute, valid_media_mime

logger = logging.getLogger(__name__)
INVITE = "/api/mesh/ephemeral-invite"
WORKER = API + "worker.py"
QUICK_TUNNEL = API + "quick-tunnel"
EPHEMERAL_EXEC_ROUTE = re.compile(r"/api/mesh/ephemeral/([a-z0-9][a-z0-9_-]{0,31})/exec")
REVERSE_ROUTES = {
    WORKER: "GET", API + "connect": "POST", API + "poll": "POST",
    API + "reply": "POST", API + "disconnect": "POST",
}
COMPUTE_ROUTE = re.compile(r"/api/compute/([a-z0-9][a-z0-9_-]{0,31})/(v1/models|v1/chat/completions|snippet|bind)")
COMPUTE_METHODS = {"v1/models": "GET", "v1/chat/completions": "POST", "snippet": "GET", "bind": "POST"}
_CAPS = ("compute", "drop", "telemetry")
_OPS = {"init", "chunk", "finish", "cancel", "recent", "status", "read"}
_MAX_NODES = 16
_MAX_INVITES = 64
_INVITE_RATE_WINDOW = 60
_INVITE_PREFIX_LIMIT = 5
_INVITE_PEER_LIMIT = 60
_HEARTBEAT_INTERVAL = 10
_CONTROL_LIMIT = 16 << 10
_PICKUP_TIMEOUT = 22
_EXECUTION_TIMEOUT = 28


def _utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z")


def _error(status, code):
    raise AdapterError(status, code, code.replace("_", " "))


def _object(raw, limit=_CONTROL_LIMIT):
    obj = decode_json(raw, max_bytes=limit)
    if not isinstance(obj, dict):
        raise ValueError("Expected JSON object")
    return obj


def _int(obj, name, default, minimum, maximum):
    value = obj.get(name, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("Integer outside supported range")
    return value


def _endpoint(value, *, configured=False):
    url, loop = endpoint_parts(value)
    if url.hostname.endswith(".trycloudflare.com"):
        mode = "quick-tunnel"
    elif loop:
        mode = "loopback"
    else:
        mode = "configured" if configured else "custom"
    return value.rstrip("/"), mode


def _hub_origin(hub):
    host = getattr(hub, "bound_host", "127.0.0.1")
    host = {"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "localhost": "127.0.0.1",
            "::": "::1"}.get(host, host)
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    authority = f"[{host}]" if ":" in host else host
    return f"http://{authority}:{getattr(hub, 'port', 18089)}", loopback


def _snippet(endpoint, token, digest, hub_id, public, *, allow_commands=False):
    # Use a direct HTTP client: no redirects, ambient proxies or credential forwarding.
    extra = ", allow_commands=True" if allow_commands else ""
    return "\n".join((
        "import hashlib, hmac, http.client, urllib.parse",
        f"u = urllib.parse.urlsplit({endpoint!r}); c = "
        "(http.client.HTTPSConnection if u.scheme == 'https' else http.client.HTTPConnection)"
        f"(u.hostname, u.port, timeout=10); c.request('GET', u.path.rstrip('/') + {WORKER!r}, "
        f"headers={{'X-HyperADE-Invite': {token!r}}}); r = c.getresponse(); "
        "source = r.read(131073); c.close()",
        f"scope = {{'__name__': 'ephemeral_runtime'}}; "
        f"exec(compile(source, 'worker.py', 'exec'), scope) if r.status == 200 and len(source) <= 131072 "
        f"and hmac.compare_digest(hashlib.sha256(source).hexdigest(), {digest!r}) "
        "else (_ for _ in ()).throw(RuntimeError('Worker download or integrity check failed')); "
        f"scope['Worker']({endpoint!r}, {token!r}, {hub_id!r}, {public!r}{extra}).run()",
    ))


def _runpod_snippet(endpoint, token, digest, hub_id, public, *, allow_commands=False):
    # Single-line shell command: feed token via builtin printf stdin (never python3 argv),
    # keeping constant Python source and quoted non-secret args in sys.argv.
    extra = ", allow_commands=True" if allow_commands else ""
    code = (
        "import hashlib, hmac, http.client, sys, urllib.parse; "
        "ep, dig, hid, pub = sys.argv[1:5]; tok = sys.stdin.read().strip(); "
        "u = urllib.parse.urlsplit(ep); "
        "c = (http.client.HTTPSConnection if u.scheme == 'https' else http.client.HTTPConnection)"
        "(u.hostname, u.port, timeout=10); "
        f"c.request('GET', u.path.rstrip('/') + {WORKER!r}, headers={{'X-HyperADE-Invite': tok}}); "
        "r = c.getresponse(); s = r.read(131073); c.close(); "
        "ns = {'__name__': 'ephemeral_runtime'}; "
        "exec(compile(s, 'worker.py', 'exec'), ns) if r.status == 200 and len(s) <= 131072 "
        "and hmac.compare_digest(hashlib.sha256(s).hexdigest(), dig) "
        "else (_ for _ in ()).throw(RuntimeError('Worker download or integrity check failed')); "
        f"w = ns['Worker'](ep, tok, hid, pub{extra}, provider='runpod'); del tok; w.run()"
    )
    feed = "printf %s " + shlex.quote(token)
    invoke = " ".join(shlex.quote(part) for part in ("python3", "-c", code, endpoint, digest, hub_id, public))
    return f"{feed} | {invoke}"


@dataclass(frozen=True)
class _Notice:
    node_id: str
    session_id: str
    name: str
    expires_at: float
    retired: Event


class _Task:
    def __init__(self, kind, headers, raw, now, *, execution_timeout=_EXECUTION_TIMEOUT):
        self.id = secrets.token_hex(16)
        self.wire = dict(task_id=self.id, kind=kind, headers=headers, body_b64=base64.b64encode(raw).decode("ascii"))
        self.kind = kind
        self.limit = (MEDIA_LIMIT if kind == "drop_read" else RESPONSE_LIMIT if kind.startswith("compute_")
                      else EXEC_RESPONSE_LIMIT if kind == "exec" else _CONTROL_LIMIT)
        self.execution_timeout = execution_timeout
        self.pickup_deadline = now + _PICKUP_TIMEOUT
        self.execution_deadline = None
        self.result = None


class EphemeralNode:
    def __init__(self, manager, node_id, session_id, row, now):
        self.manager, self.node_id, self.session_id = manager, node_id, session_id
        self.name, self.capabilities = row["label"], row["capabilities"]
        self.scopes = row.get("scopes", self.capabilities)
        self.joined_at = self.last_seen = now
        self.expires_at = now + row["session_ttl_seconds"]
        self.warning_before_s = row["warning_before_s"]
        self.warned, self.online, self.polling = False, True, False
        self.retired = Event()
        self.offline_at = None
        self.compute, self.bound = {}, set()
        self.compute_token = secrets.token_hex(32)
        self.drop_enabled, self.rtt_ms = False, None
        self.queue, self.inflight = deque(), None

    def snapshot(self):
        caps = {key: key in self.capabilities for key in _CAPS}
        caps.update(agents=False, drop=self.drop_enabled)
        return dict(id=self.node_id, name=self.name, kind="ephemeral", transport="reverse_tunnel",
                    adapters=[], extensions={}, drop_enabled=self.drop_enabled, online=self.online,
                    capabilities=caps, rtt_ms=self.rtt_ms if self.online else None,
                    compute=dict(self.compute, bound_consumers=sorted(self.bound)),
                    ephemeral=dict(session_id=self.session_id, joined_at=_utc(self.joined_at),
                                   expires_at=_utc(self.expires_at), warning_before_s=self.warning_before_s,
                                   auto_archive=True, allow_commands="exec" in self.scopes,
                                   scopes=list(self.scopes)))

    def request(self, method, target, headers, body, *, binding=None):
        op = target.removeprefix(PREFIX + "/drop/")
        if (target != PREFIX + "/drop/" + op or op not in _OPS
                or method != ("GET" if op == "recent" else "POST")):
            _error(404, "not_found")
        forwarded = {}
        if op == "chunk":
            # The owner handler verified and spooled the incoming body first.
            if binding is None or not hasattr(body, "read") or not hasattr(body, "seek"):
                _error(400, "invalid_drop_chunk")
            body.seek(0)
            raw = body.read(CHUNK_LIMIT + 1)
            if len(raw) > CHUNK_LIMIT:
                _error(413, "payload_too_large")
            forwarded = {key: headers[key] for key in DROP_HEADERS}
            forwarded[DROP_HEADERS[0]] = forwarded[DROP_HEADERS[0]].lower()
        else:
            raw = body or b""
            if len(raw) > _CONTROL_LIMIT:
                _error(413, "payload_too_large")
        return self.manager.submit(self, "drop_" + op, forwarded, raw)


class EphemeralManager:
    def __init__(self, hub, *, endpoint=None, clock=time.time, heartbeat_timeout_s=25.0, grace_period_s=120.0):
        self.hub, self.clock = hub, clock
        self.task_clock = time.monotonic
        self.heartbeat, self.grace = heartbeat_timeout_s, grace_period_s
        self.configured = None
        if endpoint is not None:
            self.configured = _endpoint(endpoint, configured=True)
        elif (value := os.environ.get("HYPERADE_EPHEMERAL_ENDPOINT")):
            try:
                self.configured = _endpoint(value, configured=True)
            except ValueError:
                pass
        self.source = worker_source_bytes()
        if len(self.source) > 131072:
            raise ValueError("Worker artifact exceeds download limit")
        self.digest = hashlib.sha256(self.source).hexdigest()
        self.cv, self.stopped = Condition(), Event()
        self.store = SessionStore(max_sessions=_MAX_NODES, clock=clock)
        self.mac = SessionMacVerifier(self.store, clock=clock, max_nonces=16384)
        self.nodes, self.invites = {}, {}
        self._notices = deque()
        self._notifying = False
        self.prefix_failures, self.peer_failures = OrderedDict(), OrderedDict()
        self.archived = deque(maxlen=16)
        self.quick_tunnel = QuickTunnel(stop_listener=stop_listener)
        self.thread = None

    def _start(self):
        if not self.stopped.is_set() and (self.thread is None or not self.thread.is_alive()):
            self.thread = Thread(target=self._monitor, name="ephemeral-lifecycle", daemon=True)
            self.thread.start()

    def _monitor(self):
        while True:
            with self.cv:
                self.cv.wait_for(lambda: self.stopped.is_set() or (self._notices and not self._notifying), 1)
                if self.stopped.is_set():
                    return
            self.tick()

    def _queue_notice(self, node, kind, now):
        snapshot = _Notice(node.node_id, node.session_id, node.name, node.expires_at, node.retired)
        self._notices.append((snapshot, kind, now))
        # Never make a request (especially an already committed poll) wait on delivery.
        self.cv.notify_all()

    def _drain_notices(self):
        with self.cv:
            if self._notifying or not self._notices:
                return
            self._notifying = True
        try:
            while True:
                with self.cv:
                    if not self._notices:
                        return
                    snapshot, kind, now = self._notices.popleft()
                    node = self.nodes.get(snapshot.node_id)
                    if node is None or node.session_id != snapshot.session_id:
                        continue
                try:
                    self._notify(snapshot, kind, now)
                except Exception:
                    logger.warning("Could not dispatch ephemeral lifecycle notice: %s", kind)
        finally:
            with self.cv:
                self._notifying = False
                if self._notices:
                    self.cv.notify_all()

    @contextmanager
    def _lifecycle(self):
        with self.cv:
            now = self.clock()
            self._expire(now)
            yield now

    def _notify(self, node, kind, now):
        retired = getattr(node, "retired", None)
        if not self.hub.demo_mode and not self.stopped.is_set() and not (retired and retired.is_set()):
            status = {"node.online": "online", "node.offline": "offline",
                      "ephemeral.expiring": "expiring"}[kind]
            expires = _utc(node.expires_at)
            self.hub.notify_store.dispatch_event(dict(
                type=kind, ts=_utc(now), node_id=node.node_id, adapter_id="system",
                payload=dict(node_name=node.name, expires_at=expires, title=f"{node.name}: {status}",
                             message=f"{node.name} is {status}. Session expires at {expires}.")), retired=retired)

    def _remove(self, node, reason, now, *, archive=True):
        node.retired.set()
        self.store.revoke(node.session_id)
        del self.nodes[node.node_id]
        node.compute_token = None
        node.inflight = None
        node.queue.clear()
        if archive:
            self.archived.appendleft(dict(id=node.node_id, name=node.name, provider=node.compute.get("provider"),
                                          gpu_name=node.compute.get("gpu_name"), joined_at=_utc(node.joined_at),
                                          archived_at=_utc(now), reason=reason))
        self.cv.notify_all()

    def _expire(self, now):
        for token, invite in tuple(self.invites.items()):
            if now >= invite["expiry"]:
                del self.invites[token]
        for node in tuple(self.nodes.values()):
            if now >= node.expires_at:
                self._remove(node, "expired", now)
                continue
            offline_at = node.last_seen + self.heartbeat
            running_exec = (node.inflight is not None and node.inflight.kind == "exec"
                            and node.inflight.execution_deadline is not None
                            and self.task_clock() < node.inflight.execution_deadline)
            if now > offline_at and node.online and not node.polling and not running_exec:
                node.online, node.offline_at = False, offline_at
                node.compute_token = None
                self._queue_notice(node, "node.offline", now)
                self.cv.notify_all()
            if node.offline_at is not None and now >= node.offline_at + self.grace:
                self._remove(node, "heartbeat_timeout", now)
                continue
            if (not node.warned and node.warning_before_s and now >= node.expires_at - node.warning_before_s):
                node.warned = True
                self._queue_notice(node, "ephemeral.expiring", now)

    def tick(self):
        with self.cv:
            self._expire(self.clock())
        self._drain_notices()

    def _check_live(self):
        if self.hub.demo_mode:
            _error(409, "ephemeral_disabled_in_demo")
        if self.stopped.is_set() or self.hub.closed.is_set():
            _error(503, "hub_closing")

    def _clear_live(self, *, archive):
        self._notices.clear()
        self.invites.clear()
        self.prefix_failures.clear()
        self.peer_failures.clear()
        for node in tuple(self.nodes.values()):
            self._remove(node, "demo_enabled" if archive else "hub_closed", self.clock(), archive=archive)

    def enter_demo(self):
        with self.cv:
            self._clear_live(archive=False)
            self.quick_tunnel.cancel()

    def quick_tunnel_status(self):
        with self.cv:
            self._check_live()
        self.quick_tunnel.reap_pending()
        return self.quick_tunnel.status()

    def start_quick_tunnel(self, *, expected_epoch=None):
        with self.hub.write_scope(
            expected_epoch=expected_epoch, allow_demo=False,
            demo_error=("ephemeral_disabled_in_demo", 409, "Ephemeral is disabled in demo mode"),
        ), self.cv:
            self._check_live()
            primary = getattr(self.hub, "_primary", None)
            if primary is None or primary.borrowed or not primary.loopback_only:
                _error(409, "quick_tunnel_unavailable")
            run, state = self.quick_tunnel.begin()
        if run is None:
            if state == "busy":
                _error(409, "quick_tunnel_busy")
            return self.quick_tunnel.status()

        def make_listener():
            return start_listener(primary.ephemeral_listener(0))

        def pin_host(listener, host):
            if listener is not None:
                listener.ephemeral_host = host

        try:
            return self.quick_tunnel.run_started(run, make_listener, pin_host)
        except ValueError as exc:
            _error(503, str(exc))
        except RuntimeError as exc:
            code = str(exc)
            if code == "quick_tunnel_stopped" and self.hub.demo_mode:
                _error(409, "ephemeral_disabled_in_demo")
            _error(503, code)

    def stop_quick_tunnel(self, *, demo=False):
        if demo:
            self.quick_tunnel.reap_pending()
            return
        self.quick_tunnel.stop()
        with self.cv:
            self._check_live()
        return self.quick_tunnel.status()

    def begin_close(self):
        with self.cv:
            self.stopped.set()
            self.quick_tunnel.cancel()
            self.cv.notify_all()

    def close(self):
        with self.cv:
            self.stopped.set()
            self._clear_live(archive=False)
            self.quick_tunnel.cancel()
            self.cv.notify_all()
        self.quick_tunnel.reap_pending()
        if self.thread is not None:
            self.thread.join()

    def snapshot(self):
        with self._lifecycle():
            if self.hub.demo_mode:
                return [], []
            return [node.snapshot() for node in self.nodes.values()], [dict(row) for row in self.archived]

    def peek(self, node_id):
        # Registry identity only; callers may already hold a SQLite transaction.
        return None if self.hub.demo_mode else self.nodes.get(node_id)

    def get(self, node_id):
        with self._lifecycle():
            return None if self.hub.demo_mode else self.nodes.get(node_id)

    @staticmethod
    def _matches_compute_token(node, candidate):
        return (node is not None and node.online and "compute" in node.capabilities and node.compute_token is not None
                and isinstance(candidate, str) and re.fullmatch(r"[0-9a-f]{64}", candidate) is not None
                and hmac.compare_digest(node.compute_token, candidate))

    def accepts_compute_token(self, node_id, candidate):
        with self._lifecycle():
            return (not self.hub.demo_mode and not self.stopped.is_set() and not self.hub.closed.is_set()
                    and self._matches_compute_token(self.nodes.get(node_id), candidate))

    def invite(self, args):
        allowed = {"label", "ttl_seconds", "session_ttl_seconds", "warning_before_s",
                   "capabilities", "endpoint_url", "allow_commands"}
        if args.keys() - allowed:
            raise ValueError("Unexpected invite field")
        label = args.get("label", "Cloud GPU")
        if not isinstance(label, str) or not 1 <= len(label) <= 48 or not label.isprintable():
            raise ValueError("Invalid ephemeral label")
        ttl = _int(args, "ttl_seconds", 300, 30, 900)
        runtime = _int(args, "session_ttl_seconds", 14400, 60, 86400)
        warning = min(_int(args, "warning_before_s", 900, 0, 7200), runtime - 1)
        caps = args.get("capabilities", list(_CAPS))
        if not isinstance(caps, list) or len(caps) > len(_CAPS) or any(cap not in _CAPS for cap in caps):
            raise ValueError("Invalid ephemeral capabilities")
        if len(set(caps)) != len(caps):
            raise ValueError("Duplicate ephemeral capability")
        allow_commands = args.get("allow_commands", False)
        if type(allow_commands) is not bool:
            raise ValueError("Expected boolean allow_commands")
        scopes = tuple(caps) + (("exec",) if allow_commands else ())
        qt_url = None if self.hub.demo_mode else self.quick_tunnel.active_url()
        fallback = (qt_url, "quick-tunnel") if qt_url else ("https://<YOUR-TUNNEL-HOST>", "quick-tunnel-required")
        endpoint, mode = (_endpoint(args["endpoint_url"]) if "endpoint_url" in args else self.configured or fallback)
        public, hub_id = format_public_key(self.hub.public), self.hub.local_id
        with self._lifecycle() as now:
            if self.stopped.is_set() or self.hub.closed.is_set():
                _error(503, "hub_closing")
            demo = self.hub.demo_mode
            if not demo and len(self.invites) >= _MAX_INVITES:
                _error(429, "too_many_invites")
            token = secrets.token_hex(32)
            if not demo:
                self.invites[token] = dict(expiry=now + ttl, session_ttl_seconds=runtime, warning_before_s=warning,
                                           label=label, capabilities=tuple(caps), scopes=scopes)
            origin, _ = _hub_origin(self.hub)
            result = dict(invite_token=token, expires_in=ttl, expires_at=_utc(now + ttl),
                          session_ttl_seconds=runtime, warning_before_s=warning, hub_node_id=hub_id,
                          hub_public_key=public, endpoint_url=endpoint, endpoint_mode=mode, worker_sha256=self.digest,
                          allow_commands=allow_commands, scopes=list(scopes),
                          quick_tunnel_cmd=f"cloudflared tunnel --url {origin}",
                          colab_snippet=_snippet(endpoint, token, self.digest, hub_id, public,
                                                 allow_commands=allow_commands),
                          runpod_cmd=_runpod_snippet(endpoint, token, self.digest, hub_id, public,
                                                     allow_commands=allow_commands))
            if demo:
                result["demo"] = True
            if self.hub.access.enabled and mode not in ("quick-tunnel", "loopback"):
                result["endpoint_hint"] = "The published route must allow the worker API through the edge."
        return reply(result, 201)

    @staticmethod
    def _attempts(buckets, key, now):
        until, count = buckets.get(key, (0, 0))
        return (until, count) if now < until else (now + _INVITE_RATE_WINDOW, 0)

    def _find_invite(self, token, peer, now):
        well_formed = isinstance(token, str) and re.fullmatch(r"[0-9a-f]{64}", token)
        bucket = (peer, token[:8] if well_formed else "malformed")
        if self._attempts(self.prefix_failures, bucket, now)[1] >= _INVITE_PREFIX_LIMIT:
            _error(429, "invite_rate_limited")
        match = None
        if well_formed:
            for known in self.invites:
                if hmac.compare_digest(token, known):
                    match = known
        if match is not None:
            return match
        # Peer-wide throttling limits failures, not holders of valid invitations.
        if self._attempts(self.peer_failures, peer, now)[1] >= _INVITE_PEER_LIMIT:
            _error(429, "invite_rate_limited")
        self._failed_invite(bucket, now)
        _error(401, "invalid_invite")

    def _failed_invite(self, bucket, now, *, count_peer=True):
        # Requests already throttled in a prefix do not exhaust the shared peer allowance.
        for buckets, key, capacity in ((self.prefix_failures, bucket, 4096),
                                       (self.peer_failures, bucket[0], 256)):
            if buckets is self.peer_failures and not count_peer:
                continue
            until, attempts = self._attempts(buckets, key, now)
            buckets[key] = (until, attempts + 1)
            buckets.move_to_end(key)
            if len(buckets) > capacity:
                buckets.popitem(last=False)

    def download(self, token, peer, *, owner=False):
        with self._lifecycle() as now:
            self._check_live()
            if not owner:
                self._find_invite(token, peer, now)
            return 200, {"Content-Type": "text/x-python; charset=utf-8", "X-HyperADE-Worker-SHA256": self.digest,
                         "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}, self.source

    def connect(self, raw, peer):
        data = _object(raw)
        if data.keys() != {"invite_token", "public_key", "client_hello"}:
            raise ValueError("Expected an invitation and ClientHello")
        hello = data["client_hello"]
        if not isinstance(hello, dict) or hello.keys() != {
                "initiator", "responder", "timestamp", "nonce", "ephemeral", "signature"}:
            raise ValueError("Invalid ClientHello")
        node_id = validate_node_id(hello["initiator"])
        if not re.fullmatch(r"ephemeral-[a-f0-9]{1,22}", node_id):
            raise ValueError("Invalid ephemeral node ID")
        with self._lifecycle() as now:
            self._check_live()
            token = self._find_invite(data["invite_token"], peer, now)
            if (node_id in self.nodes or node_id == self.hub.local_id or node_id in self.hub.ssh_nodes
                    or node_id in getattr(self.hub, "_recovering_mesh_ids", ())
                    or any(row["id"] == node_id for row in self.hub.registry["nodes"])):
                _error(409, "node_id_in_use")
            if len(self.nodes) >= _MAX_NODES:
                _error(429, "too_many_ephemeral_nodes")
            row = self.invites[token]
            try:
                pub = parse_public_key(data["public_key"])
                acceptor = SessionAcceptor(self.hub.local_id, self.hub.seed,
                                           {node_id: pub}.get, self.store,
                                           ttl_seconds=row["session_ttl_seconds"], clock=self.clock)
                server_hello, session = acceptor.accept(ClientHello(**hello))
            except (ValueError, TypeError, OverflowError):
                self._failed_invite((peer, token[:8]), now, count_peer=False)
                _error(401, "invalid_client_hello")
            if self.clock() >= row["expiry"]:
                self.store.revoke(session.session_id)
                del self.invites[token]
                _error(401, "invalid_invite")
            del self.invites[token]
            node = EphemeralNode(self, node_id, session.session_id, row, self.clock())
            self.nodes[node_id] = node
            self._start()
            self._queue_notice(node, "node.online", node.joined_at)
        return reply(dict(node_id=node_id, session_id=node.session_id, server_hello=asdict(server_hello),
                          heartbeat_interval_s=_HEARTBEAT_INTERVAL, expires_at=_utc(node.expires_at),
                          warning_before_s=node.warning_before_s, scopes=list(node.scopes),
                          allow_commands="exec" in node.scopes))

    def body_limit(self, path, session_id):
        if path in (API + "connect", API + "poll", API + "disconnect"):
            return _CONTROL_LIMIT
        with self.cv:
            self._check_live()
            if self.store.get(session_id) is None:
                _error(401, "invalid_session")
            node = next((n for n in self.nodes.values() if n.session_id == session_id), None)
            if node is None:
                _error(401, "invalid_session")
            limit = node.inflight.limit if node.inflight else _CONTROL_LIMIT
            return 4 * ((limit + 2) // 3) + _CONTROL_LIMIT

    def _check_session(self, node, sid):
        self._check_live()
        if (node is None or self.nodes.get(node.node_id) is not node
                or node.session_id != sid or self.store.get(sid) is None):
            _error(401, "invalid_session")

    def _observe(self, node, value, now):
        if not isinstance(value, dict):
            raise ValueError("Expected telemetry object")
        reported = snapshot_compute({key: value.get(key) for key in (
            "provider", "gpu_name", "model_id", "vram_used_mb", "vram_total_mb", "tok_s", "openai_proxy_ready")}) or {}
        fields = {"provider"}
        if "telemetry" in node.capabilities:
            fields.update(("gpu_name", "vram_used_mb", "vram_total_mb", "tok_s"))
        if "compute" in node.capabilities:
            fields.update(("model_id", "openai_proxy_ready"))
        node.compute = {key: val for key, val in reported.items() if key in fields}
        node.drop_enabled = "drop" in node.capabilities and value.get("drop_enabled") is True
        rtt = value.get("rtt_ms")
        node.rtt_ms = rtt if type(rtt) in (float, int) and 0 <= rtt <= 120000 and math.isfinite(rtt) else None
        self._touch(node, now)

    def _touch(self, node, now):
        node.last_seen = now
        if not node.online:
            node.online, node.offline_at = True, None
            node.compute_token = secrets.token_hex(32)
            self._queue_notice(node, "node.online", now)

    def _discard_timed_out(self, node, now):
        changed = False
        # Two concurrent encoders can enqueue in a different order than their deadlines.
        for task in tuple(node.queue):
            if now >= task.pickup_deadline:
                node.queue.remove(task)
                changed = True
        if node.inflight is not None and now >= node.inflight.execution_deadline:
            node.inflight = None
            changed = True
        if changed:
            self.cv.notify_all()

    def _poll(self, node, sid, data):
        if data.keys() - {"telemetry", "wait_seconds"}:
            raise ValueError("Unexpected poll fields")
        wait = data.get("wait_seconds", 0)
        if type(wait) is not int:
            raise ValueError("Expected integer wait_seconds")
        with self.cv:
            self._expire(self.clock())
            self._check_session(node, sid)
            if node.polling:
                _error(429, "poll_in_progress")
            node.polling = True
        try:
            with self._lifecycle() as now:
                self._check_session(node, sid)
                self._observe(node, data.get("telemetry", {}), now)
                deadline = time.monotonic() + max(0, min(15, wait))
                while True:
                    self._discard_timed_out(node, self.task_clock())
                    task = node.queue[0] if node.inflight is None and node.queue else None
                    remaining = deadline - time.monotonic()
                    if task or remaining <= 0:
                        break
                    self.cv.wait(remaining)
                    now = self.clock()
                    self._expire(now)
                    self._check_session(node, sid)

            while True:
                response = reply(dict(ok=True, task=task.wire if task else None,
                                      server_ts=_utc(now), expires_at=_utc(node.expires_at)))
                with self._lifecycle() as now:
                    self._check_session(node, sid)
                    task_now = self.task_clock()
                    self._discard_timed_out(node, task_now)
                    if task is not None:
                        if node.inflight is not None or not node.queue or node.queue[0] is not task:
                            # A stale pickup is an empty poll, not a permanent worker disconnect.
                            task = None
                            continue
                        node.inflight = node.queue.popleft()
                        node.inflight.execution_deadline = task_now + node.inflight.execution_timeout
                        self.cv.notify_all()
                    self._touch(node, now)
                    return response
        finally:
            with self.cv:
                node.polling = False

    def _reply(self, node, sid, task, data):
        if data.keys() != {"task_id", "status", "headers", "body_b64"}:
            raise ValueError("Invalid task reply")
        if task is None or data["task_id"] != task.id:
            _error(404, "unknown_task")
        status, headers, payload = data["status"], data["headers"], data["body_b64"]
        if (type(status) is not int or not 200 <= status <= 599 or 300 <= status < 400
                or not isinstance(headers, dict) or not isinstance(payload, str)
                or len(payload) > 4 * ((task.limit + 2) // 3)):
            raise ValueError("Invalid task result")
        raw = base64.b64decode(payload, validate=True)
        if len(raw) > task.limit:
            _error(413, "payload_too_large")
        mime = headers.get("Content-Type")
        public = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if task.kind.startswith("compute_"):
            public["Content-Type"] = compute_content_type(mime)
        elif task.kind == "drop_read" and status == 200:
            name, media_mime = headers.get("X-HyperADE-Media-Name"), headers.get("X-HyperADE-Media-Mime")
            drop_media_name(name)
            if not valid_media_mime(media_mime):
                raise ValueError("Invalid media MIME")
            public.update({"Content-Type": "application/octet-stream", "X-HyperADE-Media-Name": name,
                           "X-HyperADE-Media-Mime": media_mime})
        else:
            _object(raw, task.limit)
            public["Content-Type"] = "application/json"
        if status in (204, 205) and raw:
            raise ValueError("Unexpected no-content body")
        with self._lifecycle() as now:
            self._check_session(node, sid)
            self._discard_timed_out(node, self.task_clock())
            if node.inflight is not task:
                _error(404, "unknown_task")
            self._touch(node, now)
            task.result = status, public, raw
            node.inflight = None
            self.cv.notify_all()
        return reply({"ok": True})

    def reverse(self, path, headers, raw):
        checked = self.mac.verify(headers, "POST", path, raw)
        with self._lifecycle():
            node = self.nodes.get(checked.node_id) if checked.ok else None
            sid = headers.get(HEADER_SESSION_ID)
            self._check_session(node, sid)
            self._discard_timed_out(node, self.task_clock())
            task = node.inflight
            limit = self.body_limit(path, sid)
        data = _object(raw, limit)
        if path == API + "poll":
            return self._poll(node, sid, data)
        if path == API + "reply":
            return self._reply(node, sid, task, data)
        if data:
            raise ValueError("Unexpected disconnect payload")
        with self._lifecycle() as now:
            self._check_session(node, sid)
            self._remove(node, "disconnected", now)
        return reply({"ok": True})

    def submit(self, node, kind, headers, raw, *, bearer=None, execution_timeout=_EXECUTION_TIMEOUT):
        def check():
            self._check_live()
            active = self.nodes.get(node.node_id)
            if bearer is not None and (active is not node or not self._matches_compute_token(node, bearer)):
                _error(401, "authentication_required")
            if active is not node or not node.online or node.session_id != sid or self.store.get(sid) is None:
                _error(503, "ephemeral_offline")
            if kind == "exec" and "exec" not in node.scopes:
                _error(403, "commands_not_allowed")
            if kind.startswith("compute_") and node.compute.get("openai_proxy_ready") is not True:
                _error(503, "compute_unavailable")
            if kind.startswith("drop_") and not node.drop_enabled:
                _error(404, "not_found")
            now = self.task_clock()
            self._discard_timed_out(node, now)
            if len(node.queue) + int(node.inflight is not None) >= 2:
                _error(429, "ephemeral_queue_full")
            return now

        sid = node.session_id
        with self._lifecycle():
            started = check()
        task = _Task(kind, headers, raw, started, execution_timeout=execution_timeout)
        with self._lifecycle():
            if check() >= task.pickup_deadline:
                _error(504, "ephemeral_task_timeout")
            node.queue.append(task)
            self.cv.notify_all()
            while task.result is None:
                if self.nodes.get(node.node_id) is not node:
                    _error(503, "ephemeral_offline")
                deadline = task.execution_deadline if task.execution_deadline is not None else task.pickup_deadline
                now = self.task_clock()
                if now >= deadline:
                    self._discard_timed_out(node, now)
                    _error(504, "ephemeral_task_timeout")
                self.cv.wait(deadline - now)
            return task.result

    def exec_command(self, node_id, raw):
        node_id = validate_node_id(node_id)
        node = self.peek(node_id)
        data = _object(raw, EXEC_REQUEST_LIMIT)
        argv, timeout = validate_exec_request(data)
        payload = {"argv": argv}
        if "timeout_seconds" in data:
            payload["timeout_seconds"] = timeout
        encoded = encode_json(payload)
        if len(encoded) > EXEC_REQUEST_LIMIT:
            _error(413, "payload_too_large")
        with self._lifecycle():
            self._check_live()
            if node is None or self.nodes.get(node_id) is not node:
                _error(404, "not_found")
            if "exec" not in node.scopes:
                _error(403, "commands_not_allowed")
            if not node.online:
                _error(503, "ephemeral_offline")
        return self.submit(node, "exec", {}, encoded, execution_timeout=timeout + 10)

    def compute(self, node_id, op, raw, *, bearer=None):
        node = self.peek(node_id)
        if op == "v1/chat/completions" and _object(raw, CHAT_LIMIT).get("stream") is True:
            _error(400, "streaming_not_supported")
        if op == "bind":
            data = _object(raw)
            if data.keys() != {"consumer_node_id", "action"} or data["action"] not in ("bind", "unbind"):
                raise ValueError("Invalid compute binding")
            consumer = validate_node_id(data["consumer_node_id"])
        with self._lifecycle():
            self._check_live()
            if self.nodes.get(node_id) is not node:
                node = None
            if bearer is not None and (op not in ("v1/models", "v1/chat/completions")
                                       or not self._matches_compute_token(node, bearer)):
                _error(401, "authentication_required")
            if node is None or "compute" not in node.capabilities:
                _error(404, "not_found")
            if op == "bind":
                if data["action"] == "bind":
                    if len(node.bound) >= 64 and consumer not in node.bound:
                        _error(429, "too_many_consumers")
                    node.bound.add(consumer)
                else:
                    node.bound.discard(consumer)
                info = dict(node_id=node_id, bound_consumers=sorted(node.bound))
            elif op == "snippet":
                origin, loopback = _hub_origin(self.hub)
                base, token = f"{origin}/api/compute/{node_id}/v1", node.compute_token
                info = dict(node_id=node_id, node_name=node.name, base_url=base, compute_token=token,
                            model_id=node.compute.get("model_id"), bound_consumers=sorted(node.bound),
                            openai_proxy_ready=node.online and node.compute.get("openai_proxy_ready") is True,
                            env_snippet=f'export OPENAI_BASE_URL="{base}"\nexport OPENAI_API_KEY="{token}"' if token else "",
                            curl_snippet=f'curl -H "Authorization: Bearer {token}" "{base}/models"' if token else "")
                if not loopback:
                    info["bind_hint"] = (f"Use owner authentication at {origin}, or bind the Hub to loopback "
                                         "to use the compute token.")
            elif not node.online or node.compute.get("openai_proxy_ready") is not True:
                _error(503, "compute_unavailable")
        if op in ("bind", "snippet"):
            return reply(info)
        return self.submit(node, "compute_models" if op == "v1/models" else "compute_chat", {}, raw, bearer=bearer)
