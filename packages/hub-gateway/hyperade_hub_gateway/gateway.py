"""Registry, dispatch, and one replayable event sequence across node sources."""

import http.client
import ipaddress
import os
import re
import tempfile
from collections import deque
from contextlib import closing, nullcontext
from copy import deepcopy
from itertools import islice
from pathlib import Path
from threading import Condition, Event, RLock, Thread
from urllib.parse import unquote

from hyperade_adapter_base import AdapterError, utc_now
from hyperade_loopback_auth import current
from hyperade_loopback_auth.fs import write_private
from hyperade_mesh_auth import (
    format_public_key,
    generate_keypair,
    is_allowed_ip,
    public_key_from_seed,
)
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

from .access import AccessVerifier
from .assets import AssetCache
from .demo import DemoNode
from .extensions import HubExtensions
from .local import EmbeddedNode, UnavailableNode, create_local_node
from .remote import PREFIX, CursorReset, RemoteNode, pair_remote_node, reply
from .tailscale import TAILNET, discover_peers
from .theme import ThemeStore

_ROUTE = re.compile(
    r"/api/nodes/([a-z0-9][a-z0-9_-]{0,31})(/(?:agents/[^/]+/"
    r"(?:health|workspaces|models|threads(?:/[^/]+(?:/(?:steer|stop|approve))?)?|turns)|"
    r"artifacts/(?:img|html|file)/[a-z0-9_-]+|media|drop/(?:init|chunk|finish|cancel|recent|status)|"
    r"ext/[^/]+/[^?]+))"
)


class EventLog:
    def __init__(self):
        self.seq, self.floor, self.rows, self.ready = 0, 0, deque(maxlen=512), Condition()
        self.bytes = 0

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


class Gateway:
    def __init__(self, *, data_dir="data", config=None, web_dist=None, demo=False, local_node=None,
                 discover=discover_peers, pair=pair_remote_node, ext_dirs=None):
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
        self.access = AccessVerifier(**cfg.get("cloudflare_access", {}))
        self.ingress = "cloudflare-access" if self.access.enabled else cfg["ingress_mode"]
        self.assets = AssetCache(web_dist if web_dist else Path(__file__).with_name("demo-web"))
        self.log, self.closed, self.lock, self.pair_lock = EventLog(), Event(), RLock(), RLock()
        self._closing = False
        self.demo_mode, self.discover, self.pair = demo, discover, pair
        self._ext_dirs = tuple(ext_dirs or ())
        self.local, self.data, self.seed_path, self.remote = local_node, data, data / "identity" / "mesh.key", {}
        self.local_id = validate_node_id(getattr(local_node, "node_id", "local"))
        self.local_ip = "127.0.0.1"
        self.seed, self.public = generate_keypair()
        self.simulated = {node: DemoNode(node, name, self._publish_demo) for node, name in
                          (("workstation-1", "Workstation"), ("laptop-2", "Laptop"))}
        if not demo:
            self._real()
        self.extensions = HubExtensions(self, self._ext_dirs)

    def _real(self):
        if self.local is None:
            self.local = create_local_node(self.data, ext_dirs=self._ext_dirs)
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

    def _publish(self, event, *, demo):
        with self.lock:
            if self.demo_mode != demo or self.closed.is_set():
                return
            floor = self.log.floor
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

    def _connect(self, row):
        client = RemoteNode(row, self.local_id, self.seed)
        self.remote[row["id"]] = client
        client.pump = Thread(target=self._pump, args=(row["id"], client.events, client), daemon=True)
        client.pump.start()

    def _self(self, address="127.0.0.1"):
        return {"id": self.local_id, "name": "Local node", "port": getattr(self, "port", 18089), "tailscale_ip": address,
                    "public_key": format_public_key(self.public)}

    def _peers(self):
        return [row for row in self.registry["nodes"] if row["id"] != self.local_id]

    def state(self):
        peers = self._peers()
        remote = self.remote.copy()
        demo = self.demo_mode
        local_adapters = [] if demo else (list(self.local.adapters.values()) if isinstance(self.local, EmbeddedNode)
                                          else list(self.local.adapters))
        local_extensions = {} if demo else getattr(self.local, "extensions", {})
        nodes = ([{"id": node.node_id, "name": node.name, "adapters": list(node.adapters), "drop_enabled": True,
                   "extensions": {}, "online": True}
                   for node in self.simulated.values()] if demo else
                 [{"id": self.local_id, "name": self.local.name, "adapters": local_adapters,
                   "drop_enabled": getattr(self.local, "drop_enabled", True),
                   "online": not isinstance(self.local, UnavailableNode),
                   "extensions": local_extensions if isinstance(local_extensions, dict) else {}},
                  *(dict(row, adapters=list(remote[row["id"]].adapters.values()),
                         online=remote[row["id"]].connected,
                         extensions=deepcopy(remote[row["id"]].extensions)) for row in peers if row["id"] in remote)])
        keys = ("id", "name", "tailscale_ip", "port", "public_key")
        return {"self": self._self(self.local_ip), "peers": [] if demo else [{k: n[k] for k in keys} for n in peers],
                     "nodes": nodes, "demo_mode": demo}

    def discover_nodes(self):
        if self.demo_mode:
            return {"tailscale_available": False, "self": None, "peers": []}
        result = self.discover(self._peers())
        if result["self"]:
            self.local_ip = result["self"]["tailscale_ip"]
        return result

    def pair_node(self, request):
        with self.pair_lock:
            if self.demo_mode:
                return reply({"error": "pairing_disabled_in_demo"}, 409)
            target = request.get("peer", request)
            if not isinstance(target, dict):
                raise AdapterError(400, "invalid_request", "Expected a peer object")
            ip, port, code = target.get("tailscale_ip"), target.get("port", 18090), request.get("code")
            if (not is_allowed_ip(ip, TAILNET) or type(port) is not int or not 1024 <= port <= 65535
                    or not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code)):
                raise ValueError("Expected a tailnet IP, node port and six-digit code")
            ip = str(ipaddress.ip_address(ip))
            if any(n["tailscale_ip"] == ip and n["port"] == port for n in self.registry["nodes"]):
                return reply({"error": "node_already_paired"}, 409)
            status = self.discover_nodes()
            local = status["self"]
            if not local:
                return reply({"error": "tailscale_unavailable"}, 503)
            try:
                self.seed = bytes.fromhex(current(self.seed_path))
                self.public = public_key_from_seed(self.seed)
            except FileNotFoundError:
                write_private(self.seed_path, self.seed.hex().encode("ascii"))
            peer = self.pair(ip, port, code, self._self(local["tailscale_ip"]))
            if peer["id"] in {self.local_id, *self.remote}:
                return reply({"error": "node_id_already_registered"}, 409)
            row = dict(peer, adapters=list(ADAPTER_IDS), drop_enabled=True)
            registry = validate_nodes_registry(dict(self.registry, nodes=[*self.registry["nodes"], row]))
            self._save_registry(registry)
            with self.lock:
                self.registry = registry
                self._connect(row)
            return reply({"paired": True, "peer": peer}, 201)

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
        with self.pair_lock, self.lock:
            if enabled != self.demo_mode:
                if not enabled:
                    self._real()
                self.demo_mode = enabled
                self.log.reset()

    def require_live_extensions(self):
        if self.demo_mode:
            raise AdapterError(409, "extensions_disabled_in_demo", "Extensions are disabled in demo mode")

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
        node = (self.simulated.get(node_id) if demo else
                self.local if node_id == self.local_id else self.remote.get(node_id))
        if isinstance(node, RemoteNode) and (suffix.startswith("/drop/") and not node.peer["drop_enabled"]
                or suffix.startswith("/agents/") and suffix.split("/")[2] not in node.adapters):
            return None, ""
        return node, PREFIX + suffix + ("?" + query if query else "")

    def close(self):
        with self.lock:
            if self._closing:
                return
            self._closing = True
            self.closed.set()
        with self.log.ready:
            self.log.ready.notify_all()
        self.extensions.close()
        for client in tuple(self.remote.values()):
            client.close()
        if self.local is not None:
            self.local.close()
