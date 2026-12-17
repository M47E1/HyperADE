"""Two independent Hubs with real HTTP listeners, pinned sessions and on-disk state."""

import io
import json
import os
import socket
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier, Event, RLock
from time import monotonic, sleep, time
from types import SimpleNamespace
from unittest.mock import patch

from hyperade_adapter_base import AdapterError, EventHub
from hyperade_adapter_base.discovery import find_cli
from hyperade_hub_gateway.gateway import EventLog, Gateway
from hyperade_hub_gateway.local import EmbeddedNode
from hyperade_hub_gateway.remote import PREFIX
from hyperade_hub_gateway.server import GatewayServer
from hyperade_hub_gateway.setup import SetupStore
from hyperade_mesh_auth import format_public_key, generate_keypair
from hyperade_node_agent import NodeApp, NodeServer
from hyperade_node_agent.server import _Handler
from hyperade_protocol import decode_json, encode_json, validate_agent_event

from test_hub_gateway import TOKEN, request, running
from probe_fixture import cli

IP = "127.0.0.1"
LOOPBACK = ("127.0.0.0/8",)


def unused_port():
    with socket.socket() as sock:
        sock.bind((IP, 0))
        return sock.getsockname()[1]


class LegacyPairHandler(_Handler):
    def _route(self):
        if self.command != "POST" or self.path != PREFIX + "/pair":
            return super()._route()
        payload = decode_json(self.rfile.read(int(self.headers["Content-Length"])))
        if payload.keys() != {"code", "peer"}:
            raise ValueError("Expected pairing code and peer")
        result = self.server.app.redeem_pairing_code(**payload)
        self._json(200 if result["paired"] else 403, result)


class HostPairEventTests(unittest.TestCase):
    def test_prepare_is_not_confirmation_and_only_current_signed_peer_can_confirm(self):
        hub = Gateway.__new__(Gateway)
        hub.log, hub.closed = EventLog(), Event()
        hub.lock = hub.pair_lock = RLock()
        hub.ephemeral = SimpleNamespace(cv=RLock())
        hub.demo_mode = False
        hub._host_server = SimpleNamespace(server_address=("100.64.0.1", 18090))

        def peer(node_id, name, ip):
            return dict(id=node_id, name=name, tailscale_ip=ip, port=18090,
                        public_key=format_public_key(generate_keypair()[1]))

        node = peer("remote-node", "Remote Desktop", "100.64.0.2")
        remote_hub = peer("remote-hub", "Remote Hub", node["tailscale_ip"])
        reverse = peer("local-hub", "Local Hub", "100.64.0.1")
        with patch.object(hub, "_ensure_pairing_identity"), patch.object(hub, "_self", return_value=reverse), \
             patch.object(hub, "_check_mesh_id", return_value=None), patch.object(hub, "_registry_with_peer"), \
             patch.object(hub, "_install_mesh_row") as install:
            install.side_effect = OSError("disk failure")
            with self.assertRaises(OSError):
                hub.on_mutual_pair(node, remote_hub)
            self.assertEqual(hub.log.cursor(), 0)

            install.side_effect = lambda *_: self.assertEqual(hub.log.cursor(), 0)
            self.assertEqual(hub.on_mutual_pair(node, remote_hub), reverse)
        self.assertEqual(hub.log.cursor(), 1)  # Mesh update only.
        app = NodeApp.__new__(NodeApp)
        app._mesh_lock = app._peer_lock = RLock()
        app._peers = {remote_hub["id"]: remote_hub, "other": {}}
        app._on_pair_confirmed = hub.on_pair_confirmed
        app._pair_receipt = None
        key = "1" * 32
        app._pending_pair = (key, remote_hub["id"], monotonic() + 60, node["id"], node["name"])
        for sender, attempt in (("other", key), (remote_hub["id"], "2" * 32)):
            with self.assertRaises(AdapterError):
                app.confirm_pairing(sender, attempt)
        self.assertIsNone(app._pair_receipt)
        for _ in range(2):  # Idempotent if the first HTTP reply was lost.
            self.assertEqual(app.confirm_pairing(remote_hub["id"], key), {"confirmed": True})
        self.assertEqual(hub.log.cursor(), 2)
        frame = next(hub.log.read(1, hub.closed, deadline=time() + 1))
        event = json.loads(frame.split(b"data: ", 1)[1])
        self.assertEqual(event["type"], "mesh.peer_paired")
        self.assertEqual(event["payload"], {"challenge_id": key, "node_id": node["id"], "name": node["name"]})

        # The same already-known node can confirm a later code, even if the SSE sink fails.
        app._pair_receipt = None
        app._pending_pair = ("3" * 32, *app._pending_pair[1:])
        with patch.object(hub.log, "add", side_effect=RuntimeError("event sink error")), \
             self.assertLogs("hyperade_hub_gateway.gateway", level="WARNING"):
            self.assertEqual(app.confirm_pairing(remote_hub["id"], "3" * 32), {"confirmed": True})
        self.assertEqual(app._pair_receipt["challenge_id"], "3" * 32)


class MutualPairTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        for module in ("gateway", "remote"):
            stack.enter_context(patch(f"hyperade_hub_gateway.{module}.TAILNET", LOOPBACK))
        stack.enter_context(patch("hyperade_mesh_auth.pairing._TAILNET", LOOPBACK))
        # Admit only loopback in place of the desktop tailnet interface in this fixture.
        for module in ("hyperade_protocol.listeners", "hyperade_hub_gateway.onboarding", "hyperade_node_agent.server"):
            stack.enter_context(patch(f"{module}.tailnet_ipv4", side_effect=lambda ip: IP if ip == IP else None))

    def app(self, data, name, *, embedded):
        bus = EventHub("local", "codex")
        agent = SimpleNamespace(id="codex", display_name=name + " agent", capabilities={},
                                health=lambda: {"online": True}, stream_events=bus.stream, close=bus.close)
        return NodeApp(node_id="local" if embedded else "headless", name=name, data_dir=data,
                       adapters={"codex": agent}, allowed_cidrs=LOOPBACK,
                       drop_enabled=False, embedded=embedded)

    def hub(self, name, *, port=None, demo=False):
        data = self.root / name
        app = self.app(data / "local-node", name, embedded=True)
        self.addCleanup(app.close)
        if port is not None:
            SetupStore(data).save({"host_node": {"enabled": False, "port": port}})
        hub = Gateway(data_dir=data, local_node=EmbeddedNode(app), demo=demo,
                      discover=lambda _: {"self": {"tailscale_ip": IP, "online": True}, "peers": []})
        self.addCleanup(hub.close)
        return hub

    @staticmethod
    def pair(hub, port, code):
        status, _, body = hub.pair_node({"code": code, "tailscale_ip": IP, "port": port, "mutual": True})
        return status, json.loads(body)

    def wait_connected(self, hub, target):
        node_id = target.mesh_node_id
        deadline = monotonic() + 9
        client = hub.remote[node_id]
        while not client.connected and monotonic() < deadline:
            sleep(0.02)
        self.assertTrue(client.connected, hub.state()["nodes"])
        self.assertTrue(next(node for node in hub.state()["nodes"] if node["id"] == node_id)["online"])
        for route in ("/status", "/agents/codex/health"):
            status, _, body = client.request("GET", PREFIX + route, {}, None)
            self.assertEqual(status, 200, body)
            snapshot = json.loads(body)
            if route == "/status":
                self.assertEqual(snapshot["node_id"], node_id)
                self.assertIn("codex", snapshot["adapters"])
            else:
                self.assertTrue(snapshot["online"])
        return client

    @staticmethod
    def peers(hub):
        return json.loads((hub.local.app.data_dir / "peers.json").read_bytes())

    def event(self, hub, cursor):
        frame = next(hub.log.read(cursor, hub.closed))
        return validate_agent_event(json.loads(frame.split(b"data: ", 1)[1]))

    def test_paired_agent_management_probes_mutates_and_survives_restart(self):
        # Keep real validation and subprocesses for explicit fixtures, not host CLIs.
        def explicit_only(name, explicit=None, **kwargs):
            return find_cli(name, explicit, **kwargs) if explicit is not None else None

        discovery = ExitStack()
        self.addCleanup(discovery.close)
        discovery.enter_context(patch("hyperade_adapter_base.discovery.find_cli", side_effect=explicit_only))
        discovery.enter_context(patch("hyperade_adapter_base.discovery.cli_fallbacks", return_value=()))
        discovery.enter_context(patch.dict(os.environ, LOCALAPPDATA=str(self.root), HYPERADE_ACP_CUSTOM="",
                                            HYPERADE_ENABLE_ADAPTERS=""))
        a, b = self.hub("A", port=unused_port()), self.hub("B")
        code = b.host_node_action("enable", {"port": unused_port()})
        status, paired = self.pair(a, code["port"], code["code"])
        self.assertEqual(status, 201, paired)
        self.assertTrue(paired["mutual"])
        client = self.wait_connected(a, b.local.app)
        node_id = b.local.app.mesh_node_id
        base = f"/api/nodes/{node_id}/agents/"
        exe, trace = cli(self.root, "good-acp", "ready")
        invalid, _ = cli(self.root, "non-acp", "broken")
        self.assertEqual(request(code["port"], "GET", PREFIX + "/agents/setup", auth=False)[0], 401)
        self.assertEqual(request(code["port"], "POST", PREFIX + "/agents/codex/probe", {}, auth=False)[0], 401)

        with running(GatewayServer((IP, 0), a, token=TOKEN)) as srv:
            def send(method, route, payload=None, expected=200):
                status, _, raw = request(srv.server_port, method, base + route, payload)
                self.assertEqual(status, expected, raw)
                return json.loads(raw)

            self.assertEqual(send("GET", "setup")["adapter_paths"], {})
            self.assertEqual(send("POST", "opencode/probe", {})["probe_status"], "not_installed")
            rows = {row["id"]: row for row in send("POST", "rescan", {})["diagnostics"]}
            for aid in ("agy-acp", "claude-code", "opencode"):
                self.assertEqual(rows[aid]["status"], "not_installed")
            send("POST", "path", {"adapter_id": "opencode", "path": "relative.exe"}, expected=400)
            result = send("POST", "path", {"adapter_id": "opencode", "path": str(exe)})
            self.assertEqual(result["probe_status"], "ready")
            self.assertEqual(client.adapters["opencode"]["probe_status"], "ready")
            self.assertEqual(send("POST", "opencode/probe", {})["probe_status"], "ready")
            self.assertIn('"initialize"', trace.read_text(encoding="utf-8"))

            custom = dict(action="add", id="fixture-acp", display_name="Fixture", command=str(invalid), args=[],
                          test_first=True)
            error = send("POST", "custom-acp", custom, expected=400)
            self.assertEqual(error["error"], "acp_probe_failed")
            self.assertNotIn("fixture-sensitive-output", str(error))
            self.assertFalse(send("GET", "setup")["custom_acp"])
            added = send("POST", "custom-acp", dict(custom, command=str(exe)))
            self.assertEqual(added["custom_acp"][0]["id"], "fixture-acp")
            self.assertIn("fixture-acp", client.adapters)
            self.assertEqual(send("POST", "fixture-acp/probe", {})["probe_status"], "ready")

            b.close()
            b = self.hub("B")
            self.assertEqual(b.local.app.mesh_node_id, node_id)
            self.wait_connected(a, b.local.app)
            state = send("GET", "setup")
            self.assertEqual(state["adapter_paths"], {"opencode": str(exe)})
            self.assertEqual(state["custom_acp"][0]["id"], "fixture-acp")
            send("POST", "rescan", {})
            self.assertEqual(send("POST", "fixture-acp/probe", {})["probe_status"], "ready")
            send("POST", "custom-acp", {"action": "remove", "id": "fixture-acp"})
            self.assertNotIn("fixture-acp", client.adapters)
            self.assertEqual(send("GET", "setup")["custom_acp"], [])
            a.toggle_demo(True)
            send("GET", "setup", expected=409)

    def test_one_code_bidirectional_restart_and_unpair(self):
        a = self.hub("A", port=unused_port())
        b = self.hub("B")
        b_code = b.host_node_action("enable", {"port": unused_port()})
        b_cursor = b.log.cursor()
        status, result = self.pair(a, b_code["port"], b_code["code"])
        self.assertEqual(status, 201, result)
        self.assertIs(result["mutual"], True)
        self.assertIs(result["host_confirmed"], True)
        self.assertNotIn("reverse_peer", result["peer"])
        self.assertIsNone(b.local.app.active_pairing_code())
        self.assertIsNone(a.local.app.active_pairing_code())
        self.assertEqual(self.event(b, b_cursor)["type"], "mesh.updated")
        a_id, b_id = a.local.app.mesh_node_id, b.local.app.mesh_node_id
        a_peer, b_peer = a._self(pairing=True)["id"], b._self(pairing=True)["id"]
        end = b.log.cursor()
        events = b.log.read(b_cursor, b.closed, deadline=time() + 1)
        paired = []
        for _ in range(end - b_cursor):
            event = json.loads(next(events).split(b"data: ", 1)[1])
            if event["type"] == "mesh.peer_paired":
                paired.append(event["payload"])
        receipt = {"challenge_id": b_code["challenge_id"], "node_id": a_id, "name": a.local.app.name}
        self.assertEqual(paired, [receipt])
        self.assertEqual(b.host_node_state()["pair_receipt"], receipt)
        for hub, other_id, own, reverse in ((a, b_id, a_peer, b_peer), (b, a_id, b_peer, a_peer)):
            row, = json.loads(hub.config.read_bytes())["nodes"]
            self.assertEqual((row["id"], row["hub_id"], row["reverse_peer_id"]), (other_id, own, reverse))
            self.assertEqual(set(self.peers(hub)), {reverse})
            self.assertTrue(hub.seed_path.is_file())
            self.assertTrue(SetupStore(hub.data).load()["host_node"]["enabled"])
        self.wait_connected(a, b.local.app)
        self.wait_connected(b, a.local.app)
        a.close()
        b.close()

        a, b = self.hub("A"), self.hub("B")
        self.assertEqual(a._self(pairing=True)["id"], a_peer)
        self.assertEqual(b._self(pairing=True)["id"], b_peer)
        ab, ba = self.wait_connected(a, b.local.app), self.wait_connected(b, a.local.app)
        self.assertEqual((a.local.app.mesh_node_id, b.local.app.mesh_node_id), (a_id, b_id))
        cursor = b.log.cursor()
        status, _, raw = a.unpair_node(b_id)
        self.assertEqual((status, json.loads(raw)), (200, {"unpaired": True, "node_id": b_id, "remote_revoked": True}))
        self.assertEqual(self.event(b, cursor)["type"], "mesh.updated")
        for hub in (a, b):
            self.assertEqual(hub.remote, {})
            self.assertEqual(json.loads(hub.config.read_bytes())["nodes"], [])
            self.assertEqual(self.peers(hub), {})
        self.assertIsNone(a.local.app._sessions.get(ba.sid))
        self.assertIsNone(b.local.app._sessions.get(ab.sid))

    def test_headless_current_and_legacy_fall_back_without_enabling_host(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                a = self.hub(f"A-{legacy}", port=unused_port())
                app = self.app(self.root / f"headless-{legacy}", "Standalone", embedded=False)
                server = NodeServer(app, IP, 0)
                if legacy:
                    server.RequestHandlerClass = LegacyPairHandler
                with running(server):
                    status, response = self.pair(a, server.server_port, app.issue_pairing_code().code)
                    self.assertEqual(status, 201, response)
                    self.assertIs(response["mutual"], False)
                    self.assertIsNone(a._host_server)
                    self.assertFalse(SetupStore(a.data).load()["host_node"]["enabled"])
                    self.assertNotIn("reverse_peer_id", a.remote[app.mesh_node_id].peer)
                    self.wait_connected(a, app)

    def test_explicit_false_keeps_one_direction_and_reports_it_over_http(self):
        a, b = self.hub("A"), self.hub("B")
        challenge = b.host_node_action("enable", {"port": unused_port()})
        payload = {"tailscale_ip": IP, "port": challenge["port"], "code": challenge["code"], "mutual": False}
        with running(GatewayServer((IP, 0), a, token=TOKEN)) as owner:
            status, _, response = request(owner.server_port, "POST", "/api/mesh/pair", payload)
            self.assertEqual(status, 201, response)
            self.assertEqual(set(json.loads(response)), {"paired", "peer", "transport", "mutual"})
            self.assertIs(json.loads(response)["mutual"], False)
            self.assertIsNone(a._host_server)
            self.assertEqual(b.remote, {})
            self.wait_connected(a, b.local.app)

    def test_key_conflict_rolls_back_and_demo_rejects(self):
        a, b = self.hub("A", port=unused_port()), self.hub("B")
        challenge = b.host_node_action("enable", {"port": unused_port()})
        a_app = a.local.app
        occupied = {"id": a_app.mesh_node_id, "public_key": format_public_key(generate_keypair()[1]),
                    "name": a_app.name, "tailscale_ip": IP, "port": unused_port()}
        b.registry = b._registry_with_peer(b._mesh_row(occupied, "loopback", b._self(pairing=True)["id"]))
        b._save_registry(b.registry)
        original = b.config.read_bytes()
        with self.assertRaises(AdapterError) as rejected:
            self.pair(a, challenge["port"], challenge["code"])
        self.assertEqual((rejected.exception.status, rejected.exception.code), (409, "node_id_already_registered"))
        self.assertEqual(self.peers(b), {})
        self.assertEqual(b.config.read_bytes(), original)
        self.assertIsNone(a._host_server)
        self.assertFalse(a.config.exists())
        demo = self.hub("Demo", demo=True)
        self.assertEqual(self.pair(demo, challenge["port"], challenge["code"]), (409, {"error": "pairing_disabled_in_demo"}))

    def test_local_commit_failure_cleans_up_both_sides(self):
        a, b = self.hub("A", port=unused_port()), self.hub("B")
        challenge = b.host_node_action("enable", {"port": unused_port()})
        with patch.object(a, "_save_registry", side_effect=OSError("test write failure")), \
             patch.object(a, "_confirm_remote_pair") as confirm:
            with self.assertRaisesRegex(OSError, "test write failure"):
                self.pair(a, challenge["port"], challenge["code"])
            confirm.assert_not_called()
        self.assertNotIn("pair_receipt", b.host_node_state())
        self.assertIsNone(a._host_server)
        self.assertFalse(SetupStore(a.data).load()["host_node"]["enabled"])
        self.assertFalse(a.config.exists())
        self.assertEqual(b.registry["nodes"], [])
        for hub in (a, b):
            self.assertEqual(self.peers(hub), {})
            self.assertEqual(hub.remote, {})

    def test_concurrent_pair_requests_do_not_hold_callback_locks(self):
        a, b = self.hub("A"), self.hub("B")
        codes = [hub.host_node_action("enable", {"port": unused_port()}) for hub in (a, b)]
        together = Barrier(2, timeout=4)
        dial = a.pair

        def sync_pair(*args, **kwargs):
            together.wait()
            return dial(*args, **kwargs)

        a.pair = b.pair = sync_pair
        with ThreadPoolExecutor(2) as workers:
            pending = [workers.submit(self.pair, hub, remote["port"], remote["code"])
                       for hub, remote in zip((a, b), reversed(codes))]
            for task in pending:
                status, result = task.result(timeout=8)
                self.assertEqual(status, 201, result)
                self.assertIs(result["mutual"], True)
        self.wait_connected(a, b.local.app)
        self.wait_connected(b, a.local.app)

    def test_non_loopback_request_must_match_both_descriptors_to_tcp_source(self):
        app = self.app(self.root / "node", "Standalone", embedded=False)
        self.addCleanup(app.close)
        source = "100.64.3.2"
        identity = {"id": "client", "name": "Client", "public_key": format_public_key(generate_keypair()[1]),
                    "tailscale_ip": source, "port": 18090}
        mutual = dict(identity, id="client-node", public_key=format_public_key(generate_keypair()[1]))
        code = app.issue_pairing_code().code
        for changed in ("hub", "node", None):
            peer = dict(identity, tailscale_ip="100.64.3.7") if changed == "hub" else identity
            node = dict(mutual, tailscale_ip="100.64.3.7") if changed == "node" else mutual
            raw = encode_json({"code": code, "peer": peer, "mutual_node": node})
            handler = _Handler.__new__(_Handler)
            handler.client_address, handler.server = (source, 54321), SimpleNamespace(app=app)
            handler.command, handler.path, handler.rfile = "POST", PREFIX + "/pair", io.BytesIO(raw)
            handler.headers = {"Content-Length": str(len(raw))}
            replies = []
            handler._json = lambda *args: replies.append(args)
            with patch("hyperade_mesh_auth.pairing._TAILNET", ("100.64.0.0/10",)):
                handler._route()
            if changed:
                self.assertEqual(replies, [(403, {"paired": False, "error": "invalid_peer"})])
                self.assertFalse((app.data_dir / "peers.json").exists())
            else:
                self.assertEqual(replies[0][0], 200)
                self.assertIs(replies[0][1]["mutual"], False)

    def test_connections_outside_allowed_cidrs_cannot_pair(self):
        app = self.app(self.root / "guarded", "Standalone", embedded=False)
        app.allowed_cidrs = ("100.64.0.0/10",)
        with running(NodeServer(app, IP, 0)) as server:
            code = app.issue_pairing_code().code
            status, _, _ = request(server.server_port, "POST", PREFIX + "/pair", {"code": code, "peer": {}}, auth=False)
            self.assertEqual(status, 403)
            self.assertEqual(app.active_pairing_code().code, code)
