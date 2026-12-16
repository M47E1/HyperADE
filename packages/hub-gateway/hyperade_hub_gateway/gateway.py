"""Registry, dispatch, and one replayable event sequence across node sources."""

import http.client
import ipaddress
import os
import re
import socket
import tempfile
from collections import deque
from contextlib import closing, nullcontext
from copy import deepcopy
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from threading import Condition, Event, RLock, Thread
from urllib.parse import quote, unquote

from hyperade_adapter_base import AdapterError, utc_now
from hyperade_loopback_auth import current
from hyperade_loopback_auth.fs import write_private
from hyperade_mesh_auth import (
    format_public_key,
    generate_keypair,
    is_allowed_ip,
    public_key_from_seed,
)
from hyperade_ops_dx.handoff import plan_cross_node_handoff
from hyperade_protocol import (
    ADAPTER_IDS,
    DEFAULT_ALLOWED_CIDRS,
    HEARTBEAT_INTERVAL,
    decode_json,
    encode_json,
    validate_adapter_id,
    validate_ext_id,
    validate_node_id,
    validate_nodes_registry,
)
from hyperade_protocol.extensions import extension_query, extension_subpath
from hyperade_protocol.listeners import tailnet_ipv4
from hyperade_qr import build_mobile_connect_url, mobile_connect_qr

from .access import AccessVerifier
from .assets import AssetCache
from .demo import DemoNode
from .ephemeral import EphemeralManager, EphemeralNode
from .onboarding import SetupOnboarding
from .local import EmbeddedNode, UnavailableNode, create_local_node
from .notify import NotifyStore
from .remote import (JSON, MEDIA_LIMIT, PREFIX, CursorReset, RemoteNode, drop_media_name, pair_remote_node, reply,
                     snapshot_capabilities, snapshot_compute, valid_media_mime)
from .tailscale import TAILNET, discover_peers
from .theme import ThemeStore

_ROUTE = re.compile(
    r"/api/nodes/([a-z0-9][a-z0-9_-]{0,31})(/(?:agents/[^/]+/"
    r"(?:health|workspaces|models|threads(?:/[^/]+(?:/(?:steer|stop|approve))?)?|turns|git/(?:summary|diff))|"
    r"artifacts/(?:img|html|file)/[a-z0-9_-]+|media|drop/(?:init|chunk|finish|cancel|recent|status)|"
    r"ext/[^/]+/[^?]+))"
)


def _drop_enabled(node):
    if isinstance(node, DemoNode):
        return True
    if isinstance(node, RemoteNode):
        return node.drop_enabled
    if isinstance(node, EmbeddedNode):
        return bool(node.app.drop_enabled)
    return bool(getattr(node, "drop_enabled", False))


def classify_transport(ip):
    """Label a literal address; this does not authorize direct pairing."""
    address = ipaddress.ip_address(ip)
    if address.is_loopback:
        return "loopback"
    return "tailscale" if is_allowed_ip(str(address), TAILNET) else "lan"


def _lan_source_ip(ip, port):
    family = socket.AF_INET6 if ipaddress.ip_address(ip).version == 6 else socket.AF_INET
    # UDP connect selects the outgoing interface without sending any data.
    with socket.socket(family, socket.SOCK_DGRAM) as route:
        route.connect((ip, port))
        return route.getsockname()[0]


def _node_state(row, *, transport, rtt_ms, configured=None, reported=None, compute=None):
    kind = row.get("kind", "host")
    caps = {"compute": compute is not None, "agents": bool(row["adapters"]), "drop": row["drop_enabled"],
            "telemetry": False}
    caps.update(snapshot_capabilities(configured))
    caps.update(snapshot_capabilities(reported))
    caps["drop"] = row["drop_enabled"]
    if kind == "host":
        caps["telemetry"] = True
    row.update(kind=kind, transport=transport, capabilities=caps, rtt_ms=rtt_ms)
    if compute is not None:
        row["compute"] = compute
    return row


class EventLog:
    def __init__(self):
        self.seq, self.floor, self.rows, self.ready = 0, 0, deque(maxlen=512), Condition()
        self.bytes = 0

    def cursor(self) -> int:
        with self.ready:
            return self.seq

    def add(self, event, *, floor=None):
        data = encode_json({key: value for key, value in event.items() if key != "seq"})[1:]
        with self.ready:
            if floor is not None and floor != self.floor:
                return
            seq = self.seq + 1
            prefix = b'id: %d\ndata: {"seq":%d,' % (seq, seq)
            size = len(prefix) + len(data) + 2
            if size > 2 << 20:
                return
            while len(self.rows) == self.rows.maxlen or self.bytes + size > 16 << 20:
                self.bytes -= self.rows.popleft()[3]
            self.seq = seq
            self.rows.append((seq, prefix, data, size))
            self.bytes += size
            self.ready.notify_all()

    def read(self, since, stop):
        with self.ready:
            first = self.rows[0][0] - 1 if self.rows else self.floor
            since = self.seq if since is None else since
            if not first <= since <= self.seq:
                raise CursorReset()
            return self._stream(since, stop, self.floor)

    def reset(self):
        with self.ready:
            self.seq += 1
            self.floor = self.seq
            self.rows.clear()
            self.bytes = 0
            self.ready.notify_all()

    def _stream(self, since, stop, floor):
        while not stop.is_set():
            with self.ready:
                self.ready.wait_for(lambda cursor=since: cursor < self.seq or stop.is_set(), HEARTBEAT_INTERVAL)
                if stop.is_set() or self.floor != floor or self.rows and since < self.rows[0][0] - 1:
                    return
                offset = len(self.rows) - (self.seq - since)
                rows = tuple(islice(self.rows, offset, offset + 32))
            if not rows:
                yield b"event: heartbeat\ndata: " + encode_json(
                    {"type": "heartbeat", "seq": 0, "ts": utc_now(), "node_id": "hub",
                     "adapter_id": "codex", "payload": {}}) + b"\n\n"
            for seq, prefix, data, _ in rows:
                if self.floor != floor:
                    return
                since = seq
                yield prefix + data + b"\n\n"


class Gateway(SetupOnboarding):
    def __init__(self, *, data_dir="data", config=None, web_dist=None, demo=False, local_node=None,
                 discover=discover_peers, pair=pair_remote_node, ext_dirs=None, notify_transport=None,
                 lan_source_ip=_lan_source_ip, ephemeral_endpoint=None, clock=None,
                 heartbeat_timeout_s=25.0, grace_period_s=120.0):
        self._started_at = datetime.now(timezone.utc)
        data = Path(os.path.abspath(data_dir))
        data.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.config, self.theme = Path(config) if config else data / "nodes.json", data / "theme-custom"
        self.theme.mkdir(mode=0o700, exist_ok=True)
        self.theme_store = ThemeStore(self.theme)
        try:
            with self.config.open("rb") as stream:
                registry = decode_json(stream.read((1 << 20) + 1))
        except FileNotFoundError:
            registry = {"schema": 1, "hub": {"ingress_mode": "tailscale-direct"}, "nodes": []}
        self.registry = validate_nodes_registry(registry)
        cfg = registry["hub"]
        self.networks = tuple(map(ipaddress.ip_network, cfg.get("allowed_cidrs", DEFAULT_ALLOWED_CIDRS)))
        self._lan_networks = tuple(map(ipaddress.ip_network, cfg.get("lan_pair_cidrs", ())))
        self.access = AccessVerifier(**cfg.get("cloudflare_access", {}))
        self.ingress = "cloudflare-access" if self.access.enabled else cfg["ingress_mode"]
        self.assets = AssetCache(web_dist if web_dist else Path(__file__).with_name("demo-web"))
        self.log, self.closed, self.lock, self.pair_lock = EventLog(), Event(), RLock(), RLock()
        self._closing = False
        self.demo_mode, self.discover, self.pair = demo, discover, pair
        self._lan_source_ip = lan_source_ip
        self._ext_dirs = tuple(ext_dirs or ())
        self.local, self.data, self.seed_path, self.remote = local_node, data, data / "identity" / "mesh.key", {}
        self.local_id = validate_node_id(getattr(local_node, "node_id", "local"))
        self.local_ip = "127.0.0.1"
        self.seed, self.public = generate_keypair()
        self.simulated = {node: DemoNode(node, name, self._publish_demo) for node, name in
                          (("workstation-1", "Workstation"), ("laptop-2", "Laptop"))}
        self.ephemeral = EphemeralManager(self, endpoint=ephemeral_endpoint,
                                          heartbeat_timeout_s=heartbeat_timeout_s, grace_period_s=grace_period_s,
                                          **({"clock": clock} if clock is not None else {}))
        self.notify_store = NotifyStore(data, transport=notify_transport)
        self._init_setup()
        if not demo:
            self._real()
        self._reload_extensions()
        if not demo:
            self._restore_host()

    def _real(self):
        self._load_setup()
        if self.local is None:
            self.local = create_local_node(self.data, custom_acp=self._setup["custom_acp"])
        peers = self._peers()
        if not self.remote:
            try:
                self.seed = bytes.fromhex(current(self.seed_path))
                self.public = public_key_from_seed(self.seed)
            except FileNotFoundError:
                if peers:
                    raise ValueError("Paired peers require the original hub identity") from None
            for row in peers:
                self._connect(row)
        if not getattr(self, "_local_started", False):
            self._local_started = True
            if hasattr(self.local, "events"):
                Thread(target=self._pump, args=(self.local_id, self.local.events), daemon=True).start()
            else:
                for adapter in self.local.adapters.values():
                    def source(since, a=adapter):
                        return (ev.to_dict() for ev in a.stream_events(since_seq=since))
                    Thread(target=self._pump, args=(self.local_id, source), daemon=True).start()

    def _publish_demo(self, event):
        self._publish(event, demo=True)

    def _live_event(self, event):
        ts = event.get("ts")
        if not isinstance(ts, str) or not ts.endswith("Z"):
            return False
        try:
            return datetime.fromisoformat(ts[:-1] + "+00:00") >= self._started_at
        except (ValueError, TypeError):
            return False

    def _publish(self, event, *, demo):
        with self.lock:
            if self.demo_mode != demo or self.closed.is_set():
                return
            floor = self.log.floor
            if not demo and self._live_event(event):
                self.notify_store.dispatch_event(event)
        self.log.add(event, floor=floor)

    def _pump(self, node_id, source, client=None):
        stop = self.closed if client is None else client.stopped
        since = 0

        while not self.closed.is_set() and not stop.is_set():
            if self.demo_mode:
                stop.wait(0.5)
                continue
            try:
                events = source(since)
                with (closing(events) if client is not None else nullcontext(events)) as stream:
                    for event in stream:
                        if self.closed.is_set() or stop.is_set() or self.demo_mode:
                            break
                        if client is not None:
                            client.schedule_adapters()
                        if event["type"] != "heartbeat" and (since is None or event["seq"] > since):
                            since = event["seq"]
                            if client is not None and client.allowlist is not None and event["adapter_id"] not in client.allowlist:
                                continue
                            with self.lock:
                                if client is not None and self.remote.get(node_id) is not client:
                                    break
                                self._publish(dict(event, node_id=node_id), demo=False)
            except CursorReset:
                if since is not None:
                    # Replay from zero after a restart; an evicted zero needs the live edge instead.
                    since = 0 if since > 0 else None
                    continue
            except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException, AdapterError):
                pass
            stop.wait(0.5)

    def _remote_connection_changed(self, client, connected):
        node_id = client.peer["id"]
        with self.lock:
            if self.demo_mode or self.closed.is_set() or client.stopped.is_set() or self.remote.get(node_id) is not client:
                return
            self.notify_store.dispatch_event({"type": "node.online" if connected else "node.offline",
                                              "ts": utc_now(), "node_id": node_id, "adapter_id": "system",
                                              "payload": {"node_name": client.peer["name"]}})

    def _connect(self, row):
        # Registry entries without hub_id were paired with the visible local ID.
        client = RemoteNode(row, row.get("hub_id", self.local_id), self.seed,
                            on_connection_change=self._remote_connection_changed)
        self.remote[row["id"]] = client
        client.pump = Thread(target=self._pump, args=(row["id"], client.events, client), daemon=True)
        client.pump.start()

    def _self(self, address="127.0.0.1", *, pairing=False):
        name = getattr(self.local, "name", "Local node") if self.local is not None else "Local node"
        identity = "hub-" + self.public.hex()[:24] if pairing else self.local_id
        return {"id": identity, "name": name, "port": getattr(self, "port", 18089), "tailscale_ip": address,
                    "public_key": format_public_key(self.public)}

    def _peers(self):
        return [row for row in self.registry["nodes"] if row["id"] != self.local_id]

    def state(self):
        # Capture before collecting nodes so events published during recovery remain replayable.
        event_cursor = self.log.cursor()
        peers = self._peers()
        remote = self.remote.copy()
        demo = self.demo_mode
        if demo:
            nodes = [_node_state(
                {"id": node.node_id, "name": node.name, "adapters": list(node.adapters),
                 "drop_enabled": _drop_enabled(node), "extensions": {}, "online": True},
                transport="loopback" if node.node_id == "workstation-1" else "tailscale",
                rtt_ms=0.0 if node.node_id == "workstation-1" else 2.4)
                for node in self.simulated.values()]
        else:
            local = self.local
            local_row = next((row for row in self.registry["nodes"] if row["id"] == self.local_id), {})
            if isinstance(local, EmbeddedNode):
                health = local.app.health()
                adapters, extensions = list(health["adapters"].values()), health.get("extensions", {})
            else:
                health = {"capabilities": getattr(local, "capabilities", None), "compute": getattr(local, "compute", None)}
                adapters, extensions = list(local.adapters), getattr(local, "extensions", {})
            online = not isinstance(local, UnavailableNode)
            nodes = [_node_state(
                {"id": self.local_id, "name": local.name, "adapters": adapters,
                 "kind": local_row.get("kind", "host"), "drop_enabled": _drop_enabled(local),
                 "online": online, "extensions": extensions if isinstance(extensions, dict) else {}},
                transport="loopback", rtt_ms=0.0 if online else None,
                configured=local_row.get("capabilities"), reported=health.get("capabilities"),
                compute=snapshot_compute(health.get("compute")))]
            for row in peers:
                if (node := remote.get(row["id"])) is None:
                    continue
                online = node.connected
                nodes.append(_node_state(dict(row, adapters=list(node.adapters.values()), drop_enabled=_drop_enabled(node),
                                              online=online, extensions=deepcopy(node.extensions)),
                                         transport=row.get("transport") or classify_transport(row["tailscale_ip"]),
                                         rtt_ms=node.rtt_ms if online else None, configured=row.get("capabilities"),
                                         reported=node.capabilities, compute=deepcopy(node.compute)))
        keys = ("id", "name", "tailscale_ip", "port", "public_key")
        ephemeral, archived = self.ephemeral.snapshot() if not demo else ([], [])
        return {"self": self._self(self.local_ip), "peers": [] if demo else [{k: n[k] for k in keys} for n in peers],
                     "nodes": nodes + ephemeral, "demo_mode": demo, "event_cursor": event_cursor,
                     "archived_ephemeral": archived}

    def discover_nodes(self):
        if self.demo_mode:
            return {"tailscale_available": False, "self": None, "peers": []}
        result = self.discover(self._peers())
        if result["self"]:
            self.local_ip = result["self"]["tailscale_ip"]
        return result

    def onboarding_qr(self, host=None):
        with self._setup_lock:
            return self._onboarding_qr(host)

    def _onboarding_qr(self, host):
        demo = self.demo_mode
        port, bound = getattr(self, "port", 18089), getattr(self, "bound_host", "127.0.0.1")
        secondary = self._mobile_server if not demo else None
        secondary_ip = secondary.server_address[0] if secondary else None
        primary = self._primary
        if secondary_ip is not None and host in (None, secondary_ip):
            bound = secondary_ip
        explicit = host is not None
        try:
            listener = ipaddress.ip_address(bound.strip("[]"))
        except ValueError:
            listener = None
        localhost = bound.lower().rstrip(".") == "localhost"
        loopback = localhost or (listener is not None and listener.is_loopback)
        concrete = listener is not None and not (listener.is_loopback or listener.is_unspecified)
        tail_ip = secondary_ip
        if not demo and not tail_ip and not explicit and not concrete:
            tail_ip = tailnet_ipv4(self.local_ip) or self._tail_ip()
        warnings = []
        if demo:
            warnings.append("Demo mode: this QR does not connect to a live node.")
        if not explicit:
            if demo:
                host = "127.0.0.1"
            else:
                fallback = "127.0.0.1" if localhost else bound
                if loopback or not bound or listener is not None and listener.is_unspecified:
                    if tail_ip:
                        host = tail_ip
                    elif is_allowed_ip(self.local_ip, TAILNET):
                        host = self.local_ip
                if host is None:
                    try:
                        build_mobile_connect_url(fallback, port, ticket=None, scheme="http")
                    except ValueError:
                        warnings.append("Listener host is outside private/Tailscale HTTP QR bounds; using loopback.")
                        host = "127.0.0.1"
                    else:
                        host = fallback
        rendered = mobile_connect_qr(host, port, ticket=None, scheme="http")
        address = ipaddress.ip_address(host.strip("[]"))
        if address.is_loopback:
            warnings.append("Loopback target only works on the hub machine, not a separate phone.")
        elif loopback:
            warnings.append("Loopback listener cannot accept connections from a separate phone.")
        if explicit and concrete and listener != address:
            warnings.append(f"The hub is bound specifically to {bound} and will not listen on {host}.")
        if self.ingress == "cloudflare-access":
            warnings.append("Cloudflare Access ingress still requires authorization; the direct HTTP QR does not include it.")
        reachable = (not demo and not (address.is_loopback or address.is_unspecified) and not loopback
                     and (not concrete or listener == address) and self.ingress == "tailscale-direct")
        if reachable and tuple(map(str, self.networks)) != DEFAULT_ALLOWED_CIDRS:
            warnings.append("The phone's source IP must be allowed by hub.allowed_cidrs.")
        return dict(url=rendered["url"], svg=rendered["svg"], host=host, port=port, ingress=self.ingress,
                    bound_host=bound, demo_mode=demo, warnings=warnings, reachable_from_phone=reachable,
                    tailscale_available=tail_ip is not None, tailscale_ip=tail_ip,
                    mobile_tailscale_enabled=secondary is not None,
                    mobile_tailscale_configured=self._setup["mobile_tailscale"]["enabled"],
                    mobile_tailscale_can_enable=bool(not demo and primary and primary.loopback_only
                                                     and self.ingress == "tailscale-direct"),
                    **({"error": self._mobile_error or self._setup_error} if self._mobile_error or self._setup_error else {}))

    def pair_node(self, request):
        with self.pair_lock:
            if self.demo_mode:
                return reply({"error": "pairing_disabled_in_demo"}, 409)
            target = request.get("peer", request)
            if not isinstance(target, dict):
                raise AdapterError(400, "invalid_request", "Expected a peer object")
            ip, port, code = target.get("tailscale_ip"), target.get("port", 18090), request.get("code")
            tailnet = is_allowed_ip(ip, TAILNET)
            if (not (tailnet or is_allowed_ip(ip, self._lan_networks))
                    or type(port) is not int or not 1024 <= port <= 65535
                    or not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code)):
                raise ValueError("Expected a tailnet or explicitly allowed LAN IP, node port and six-digit code")
            ip = str(ipaddress.ip_address(ip))
            if any(n["tailscale_ip"] == ip and n["port"] == port for n in self.registry["nodes"]):
                return reply({"error": "node_already_paired"}, 409)
            if tailnet:
                transport, options = "tailscale", {}
                local = self.discover_nodes()["self"]
                if not local:
                    return reply({"error": "tailscale_unavailable"}, 503)
                source_ip = local["tailscale_ip"]
            else:
                transport, options = "lan", {"allowed_cidrs": self._lan_networks}
                try:
                    source_ip = self._lan_source_ip(ip, port)
                except OSError as exc:
                    raise ValueError("No LAN route to the peer") from exc
                if (not is_allowed_ip(source_ip, self._lan_networks) or classify_transport(source_ip) != "lan"
                        or ipaddress.ip_address(source_ip).version != ipaddress.ip_address(ip).version):
                    raise ValueError("Hub source IP must be inside an explicitly allowed LAN network")
                source_ip = str(ipaddress.ip_address(source_ip))
            try:
                self.seed = bytes.fromhex(current(self.seed_path))
                self.public = public_key_from_seed(self.seed)
            except FileNotFoundError:
                write_private(self.seed_path, self.seed.hex().encode("ascii"))
            identity = self._self(source_ip, pairing=True)
            peer = self.pair(ip, port, code, identity, **options)
            # Serialize the ID check and publication with ephemeral connects.
            with self.lock, self.ephemeral.cv:
                if peer["id"] in {self.local_id, *self.remote} or self.ephemeral.get(peer["id"]) is not None:
                    return reply({"error": "node_id_already_registered"}, 409)
                # The schema's full allowlist permits discovery, not a capability claim.
                row = dict(peer, adapters=list(ADAPTER_IDS), drop_enabled=False, kind="host", transport=transport,
                           hub_id=identity["id"])
                registry = validate_nodes_registry(dict(self.registry, nodes=[*self.registry["nodes"], row]))
                self._save_registry(registry)
                self.registry = registry
                self._connect(row)
            return reply({"paired": True, "peer": peer, "transport": transport}, 201)

    def _save_registry(self, registry):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.config.parent, delete=False) as stream:
                tmp = Path(stream.name)
                stream.write(encode_json(registry))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.config)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    def unpair_node(self, node_id: str):
        with self.pair_lock:
            if self.demo_mode:
                return reply({"error": "pairing_disabled_in_demo"}, 409)
            node_id = validate_node_id(node_id)
            if node_id == self.local_id:
                return reply({"error": "cannot_unpair_local"}, 400)
            client = self.remote.get(node_id)
            if client is None:
                return reply({"error": "not_found"}, 404)
            registry = dict(self.registry, nodes=[row for row in self.registry["nodes"] if row["id"] != node_id])
            self._save_registry(registry)
            with self.lock:
                self.registry = registry
                del self.remote[node_id]
            try:
                revoked = client.revoke()
            finally:
                client.close()
                client.pump.join(timeout=2.25)
            return reply({"unpaired": True, "node_id": node_id, "remote_revoked": revoked})

    def toggle_demo(self, enabled):
        with self._setup_lock, self.pair_lock, self.lock:
            if enabled != self.demo_mode:
                if not enabled:
                    self._real()
                self.demo_mode = enabled
                if enabled:
                    self._stop_mobile()
                    self._stop_host()
                    self.ephemeral.enter_demo()
                else:
                    self._reload_extensions()
                    self._restore_host()
                    self._restore_mobile()
                self.log.reset()

    def require_live_extensions(self):
        if self.demo_mode:
            raise AdapterError(409, "extensions_disabled_in_demo", "Extensions are disabled in demo mode")

    def _node(self, node_id, demo):
        if demo:
            return self.simulated.get(node_id)
        return self.local if node_id == self.local_id else self.remote.get(node_id) or self.ephemeral.get(node_id)

    @staticmethod
    def _handoff_request(node, suffix, headers, body, expected):
        try:
            status, response_headers, raw = node.request("POST", PREFIX + suffix, headers, body)
        except (OSError, http.client.HTTPException):
            raise AdapterError(502, "node_transport_failed", "Drop handoff request failed") from None
        except (ValueError, TypeError, KeyError, AttributeError):
            raise AdapterError(502, "invalid_node_response", "Invalid Drop handoff response") from None
        if status != expected:
            if type(status) is int and 400 <= status <= 599:
                code = "not_found" if status == 404 else "node_request_failed"
                raise AdapterError(status, code, "Drop handoff request rejected")
            raise AdapterError(502, "invalid_node_response", "Invalid Drop handoff response")
        return response_headers, raw

    def drop_handoff(self, request):
        if not isinstance(request, dict) or request.keys() != {"source_node_id", "target_node_id", "filename"}:
            raise ValueError("Expected source_node_id, target_node_id and filename")
        source_id, target_id, filename = request["source_node_id"], request["target_node_id"], request["filename"]
        plan = plan_cross_node_handoff(source_id, target_id, filename, 0)
        with self.lock:
            source, target = self._node(source_id, self.demo_mode), self._node(target_id, self.demo_mode)
        if source is None or target is None:
            raise AdapterError(404, "not_found", "Node not found")
        if isinstance(target, EphemeralNode):
            raise AdapterError(404, "not_found", "Drop handoff target must be a host")
        if not _drop_enabled(source):
            raise AdapterError(403, "forbidden", "Source node has Drop disabled")
        headers, body = {"Content-Type": JSON}, encode_json({"filename": filename})
        if not plan["requires_relay"]:
            response, raw = self._handoff_request(source, "/drop/handoff", headers, body, 201)
            mime, size = None, None
        else:
            media_headers, raw = self._handoff_request(source, "/drop/read", headers, body, 200)
            try:
                name = drop_media_name(media_headers["X-HyperADE-Media-Name"])
                mime = media_headers["X-HyperADE-Media-Mime"]
                if (not isinstance(raw, bytes) or media_headers.get("Content-Type") != "application/octet-stream"
                        or name != filename or not valid_media_mime(mime)):
                    raise ValueError
                size = len(raw)
                plan_cross_node_handoff(source_id, target_id, name, size)
            except (ValueError, TypeError, KeyError, AttributeError):
                raise AdapterError(502, "invalid_node_response", "Invalid Drop handoff source media") from None
            upload = {"Content-Type": "application/octet-stream", "X-HyperADE-Media-Name": quote(name, safe=""),
                      "Content-Length": str(size)}
            response, raw = self._handoff_request(target, "/media", upload, raw, 201)
        try:
            if response.get("Content-Type") != JSON:
                raise ValueError
            saved = decode_json(raw)
            key, saved_size = saved["media_id"], saved["size"]
            mime = saved["mime"] if size is None else mime
            if (saved["name"] != filename or not isinstance(key, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", key)
                    or type(saved_size) is not int or not 0 <= saved_size <= MEDIA_LIMIT
                    or size is not None and size != saved_size or not valid_media_mime(mime)):
                raise ValueError
        except (ValueError, TypeError, KeyError, AttributeError):
            raise AdapterError(502, "invalid_node_response", "Invalid Drop handoff media result") from None
        return reply(dict(mode=plan["mode"], source_node_id=source_id, target_node_id=target_id,
                          media_id=key, name=filename, size=saved_size, mime=mime), 201)

    def route_node(self, method, path, query):
        match = _ROUTE.fullmatch(path)
        if not match:
            return None, ""
        node_id, suffix = match.groups()
        ext = suffix.startswith("/ext/")
        if ext:
            self.require_live_extensions()
            _, _, ext_id, tail = suffix.split("/", 3)
            validate_ext_id(unquote(ext_id, errors="strict"))
            for part in tail.split("/"):
                decoded = unquote(part, errors="strict")
                if "/" in decoded:
                    raise ValueError("Encoded extension separator")
                extension_subpath(decoded)
            extension_query(query)
        if suffix.startswith("/agents/"):
            try:
                validate_adapter_id(suffix.split("/", 3)[2])
            except ValueError:
                return None, ""
        if suffix == "/drop/status" and query:
            return None, ""
        workspace = suffix.startswith("/agents/") and suffix.count("/") == 3 and suffix.endswith("/workspaces")
        post = suffix in ("/media", "/drop/init", "/drop/chunk", "/drop/finish", "/drop/cancel", "/drop/status") or (
            suffix.startswith("/agents/") and suffix.endswith(("/turns", "/steer", "/stop", "/approve"))
            and ("/threads/" not in suffix or suffix.count("/") == 5))
        if (method not in ("GET", "POST") or (not (workspace or ext) and (method == "POST") != post)):
            return None, ""
        demo = self.demo_mode
        if ext and demo:
            self.require_live_extensions()
        node = self._node(node_id, demo)
        if isinstance(node, EphemeralNode) and (not suffix.startswith("/drop/") or not node.drop_enabled or query):
            return None, ""
        if isinstance(node, RemoteNode) and (suffix.startswith("/drop/") and not _drop_enabled(node)
                or suffix.startswith("/agents/") and suffix.split("/")[2] not in node.adapters):
            return None, ""
        return node, PREFIX + suffix + ("?" + query if query else "")

    def close(self):
        with self._setup_lock, self.lock:
            if self._closing:
                return
            self._closing = True
            self.closed.set()
            self._stop_mobile()
            self._stop_host()
        with self.log.ready:
            self.log.ready.notify_all()
        self.ephemeral.close()
        self.notify_store.close()
        self.extensions.close()
        for client in tuple(self.remote.values()):
            client.close()
        if self.local is not None:
            self.local.close()
