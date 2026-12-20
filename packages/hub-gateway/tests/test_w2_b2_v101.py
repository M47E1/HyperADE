"""Hub contracts for local decisions, SSE invalidations and encrypted Mesh policy."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, redirect_stderr
from io import StringIO
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError
from hyperade_hub_gateway import __main__ as cli, gateway, remote
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.server import GatewayServer
from hyperade_hub_gateway.setup import SetupStore
from hyperade_mesh_auth import format_public_key, generate_keypair
from hyperade_protocol import encode_json
from hyperade_state_store import rooms
from test_hub_gateway import TOKEN, read_events, request, running


LAN = "/api/setup/lan-security"
CIDRS = ["192.168.7.0/24", "FD12:abcd::/64"]


def peer():
    return dict(id="peer", name="Desk", tailscale_ip="100.64.0.2", port=18090,
                public_key=format_public_key(generate_keypair()[1]), adapters=[], drop_enabled=False)


class HubTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name).resolve() / "data"

    @contextmanager
    def running_hub(self, **kwargs):
        hub = gateway.Gateway(data_dir=self.data, local_node=UnavailableNode(), **kwargs)
        with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server:
            self.server = server
            yield hub

    def api(self, method, path=LAN, body=None, status=200, **kwargs):
        actual, _, raw = request(self.server.server_port, method, path, body, **kwargs)
        self.assertEqual(actual, status, raw[:256])
        return json.loads(raw)

    def test_both_approval_routes_preserve_the_same_pending_handler_for_local_owner(self):
        def local_only(*args, is_loopback_owner, **kwargs):
            if not is_loopback_owner:
                raise rooms.FullAccessLocalOnly()

        with self.running_hub() as hub:
            item = hub.record_decision(source="room", kind="approval", node_id="local", adapter_id="codex",
                                       thread_id="t", request_id="r", title="Run tests", summary="Local tools")
            key = item["id"]
            execute = Mock(return_value={"ok": True})
            with patch.object(rooms, "record_tool_decision", return_value=(item, False)):
                hub.request_room_tool_decision("room", "seat", "Shell", expected_room_epoch=1,
                                               expected_seat_epoch=1, handler=execute)
            handler = hub._decision_handlers[key]
            inbox_path = f"/api/inbox/{key}/resolve"
            thread_path = "/api/nodes/local/agents/codex/threads/t/approve"
            native = {"decision": "accept", "request_id": "r"}
            turn = SimpleNamespace(decisions={"r": key})
            with (patch.object(rooms, "get_seat", return_value={"node_id": "local"}),
                  patch.object(rooms, "assert_seat_dispatch_allowed", side_effect=local_only),
                  patch.object(hub.room_runner, "starting_turn", return_value=False),
                  patch.object(hub.room_runner, "decision_turn", return_value=turn)):
                for path, body, headers in (
                    (inbox_path, {"decision": "accept"}, {"X-Forwarded-For": "192.0.2.9"}),
                    (thread_path, native, {"Sec-CH-UA-Mobile": "?1"}),
                ):
                    denied = self.api("POST", path, body, 403, headers=headers)
                    self.assertEqual(denied["status"], "pending")
                    self.assertEqual(denied["error"], rooms.FullAccessLocalOnly().code)
                    self.assertIs(hub._decision_handlers[key], handler)
                    pending = hub.list_inbox({})
                    self.assertEqual(pending["pending_count"], 1)
                    for field in ("id", "status", "title", "summary", "request_id", "epoch", "filtered"):
                        self.assertEqual(pending["items"][0][field], item[field])
                    execute.assert_not_called()
                self.assertEqual(self.api("POST", thread_path, native)["status"], "accepted")
                self.assertTrue(self.api("POST", inbox_path, {"decision": "accept"})["already_settled"])
                execute.assert_called_once()
                self.assertNotIn(key, hub._decision_handlers)

    def test_external_forbidden_receipt_preserves_both_authority_and_mirror(self):
        with self.running_hub() as hub:
            aid = hub.approvals.create({"title": "Review", "summary": "Local operation", "risk_level": "high"})["id"]
            item, = hub.list_inbox({})["items"]
            handler = hub._decision_handlers[item["id"]]
            path = f"/api/approvals/external/{aid}/respond"
            with patch.object(hub.approvals, "respond", side_effect=rooms.FullAccessLocalOnly()):
                denied = self.api("POST", path, {"decision": "approve"}, 403, headers={"User-Agent": "Mobile"})
            self.assertEqual(denied["status"], "pending")
            self.assertEqual(hub.approvals.get(aid)["status"], "pending")
            self.assertIs(hub._decision_handlers[item["id"]], handler)
            self.assertEqual(self.api("POST", path, {"decision": "approve"})["status"], "approved")
            self.assertEqual(hub.list_inbox({})["pending_count"], 0)

    def test_retired_room_binding_stays_terminal(self):
        with self.running_hub() as hub:
            item = hub.record_decision(source="room", kind="approval", node_id="local", adapter_id="codex",
                                       thread_id="t", request_id="r", handler=Mock(side_effect=rooms.StaleEpoch()))
            result = hub.resolve_decision(item["id"], "accept", owner_on_loopback=True)
            self.assertEqual(json.loads(result[2])["status"], "cancelled")
            self.assertNotIn(item["id"], hub._decision_handlers)

    def test_room_and_extension_frames_replay_with_payloads_and_a_stalled_reader(self):
        with self.running_hub() as hub, ThreadPoolExecutor(1) as pool:
            since = hub.log.cursor()
            payload = {"room_id": "room", "seat_id": "seat", "epoch": 4, "reason": "task", "extra": [1, 2]}
            hub._publish_room_event({"type": "room.updated", "payload": payload})
            self.assertGreater(hub.log.cursor(), since)
            stalled = hub.log.read(since, hub.closed)
            next(stalled)
            try:
                pool.submit(hub._reload_extensions).result(timeout=3)
            finally:
                stalled.close()
            with (patch.object(gateway.SetupOnboarding, "install_extension", return_value={}),
                  patch.object(gateway.SetupOnboarding, "toggle_extension",
                               side_effect=lambda *_: hub._reload_extensions()),
                  patch.object(gateway.SetupOnboarding, "delete_extension", return_value={}),
                  patch.object(gateway.SetupOnboarding, "extension_config", return_value={})):
                hub.install_extension("sample")
                hub.toggle_extension("sample", {"enabled": True})
                hub.toggle_extension("sample", {"enabled": False})
                hub.delete_extension("sample")
                cursor = hub.log.cursor()
                hub.extension_config("sample", None)
                hub.extension_config("sample", {"_preflight": {}})
                self.assertEqual(hub.log.cursor(), cursor)
                hub.extension_config("sample", {"label": "sample"})
            count = hub.log.cursor() - since
            self.assertGreaterEqual(count, 7)
            events = [event for event in read_events(self.server.server_port, f"/api/events?since={since}", count)
                      if event["type"] in ("room.updated", "extensions.updated")]
            self.assertEqual((events[0]["type"], events[0]["payload"]), ("room.updated", payload))
            changes = events[1:]
            self.assertTrue(all(e["type"] == "extensions.updated" for e in changes))
            self.assertEqual([e["payload"]["reason"] for e in changes],
                             ["reload", "install", "enable", "disable", "remove", "config"])
            versions = [e["payload"]["version"] for e in changes]
            self.assertTrue(all(type(v) is int for v in versions))
            self.assertEqual(versions, sorted(set(versions)))
            self.assertEqual([e["seq"] for e in events], sorted({e["seq"] for e in events}))

    def test_gateway_settings_save_keeps_the_private_interpreter(self):
        self.data.mkdir(mode=0o700)
        path = str(self.data / "private interpreter" / "python")
        SetupStore(self.data).save({"crypto_python": path})
        with self.running_hub() as hub:
            self.assertFalse(hub._setup_error)
            self.assertEqual(hub._setup["crypto_python"], path)
            self.assertNotIn("crypto_python", self.api("GET", "/api/setup/state", status=401, auth=False))
            host = {"enabled": False, "port": 19090}
            with hub._setup_lock, hub._hold_instance():
                hub._save_setup(host_node=host)
            self.assertEqual(hub._setup["crypto_python"], path)
            saved = SetupStore(self.data).load()
            self.assertEqual(saved["host_node"], host)
            self.assertEqual(saved["crypto_python"], path)

    def test_encryption_default_before_registry_initialization(self):
        hub = gateway.Gateway.__new__(gateway.Gateway)
        self.assertIs(hub.require_encryption, False)
        for registry in (None, {}, {"hub": {}}):
            hub.registry = registry
            self.assertIs(hub.require_encryption, False)
        hub.registry = {"hub": {"require_encryption": True}}
        self.assertIs(hub.require_encryption, True)

    def test_lan_security_preserves_ingress_and_persists_partial_updates(self):
        with patch.object(gateway.aead, "is_available", return_value=False):
            with self.running_hub() as hub:
                original = hub.networks
                self.assertEqual(self.api("GET"),
                                 dict(require_encryption=False, lan_pair_cidrs=[], crypto_available=False))
                self.assertFalse(self.api("PUT", body={"lan_pair_cidrs": CIDRS})["require_encryption"])
                policy = self.api("POST", body={"require_encryption": True})
                self.assertEqual(policy, dict(require_encryption=True, lan_pair_cidrs=CIDRS, crypto_available=False))
                self.assertEqual(hub.networks, original)
                self.assertEqual(list(map(str, hub._lan_networks)), [CIDRS[0], "fd12:abcd::/64"])
                saved = json.loads(hub.config.read_bytes())
                self.assertNotIn("crypto_available", saved["hub"])
                self.assertEqual(saved["hub"]["lan_pair_cidrs"], CIDRS)
            with self.running_hub():
                self.assertEqual(self.api("GET"), policy)
                self.assertEqual(self.api("PUT", body={"lan_pair_cidrs": []})["lan_pair_cidrs"], [])

    def test_lan_security_rejects_unsafe_inputs_without_mutating_disk_or_memory(self):
        with self.running_hub() as hub:
            policy = self.api("POST", body={"lan_pair_cidrs": CIDRS})
            before = hub.config.read_bytes()
            registry = hub.registry
            for changes in ({}, {"crypto_available": True}, {"require_encryption": 1}, {"allowed_cidrs": []},
                            {"lan_pair_cidrs": "10.0.0.0/8"}, {"lan_pair_cidrs": [None]},
                            *({"lan_pair_cidrs": [CIDRS[0], bad], "require_encryption": True}
                              for bad in ("10.0.0.1/24", "fe80::/10", "::/0", "10.0.0.0", "8.8.8.8/32"))):
                with self.subTest(changes=changes):
                    self.api("PUT", body=changes, status=400)
            with patch.object(gateway.os, "replace", side_effect=OSError):
                self.api("POST", body={"require_encryption": True}, status=502)
            self.assertEqual(self.api("GET"), policy)
            self.assertIs(hub.registry, registry)
            self.assertEqual(hub.config.read_bytes(), before)

    def test_lan_security_is_exclusive_to_the_authenticated_primary_desktop(self):
        write = {"require_encryption": True}
        cases = (("GET", None), ("PUT", write), ("POST", write))
        with self.running_hub() as hub:
            for method, body in cases:
                denied = self.api(method, body=body, status=401, auth=False)
                self.assertEqual(denied["error"], "authentication_required")
                self.api(method, LAN + "?x=1", body, 400)
                for headers in ({"Forwarded": "for=192.0.2.1"}, {"User-Agent": "Mobile"},
                                {"Authorization": "Bearer scoped"}, {"Sec-CH-UA-Mobile": "?1"}):
                    denied = self.api(method, body=body, status=403, headers=headers)
                    self.assertEqual(denied["error"], "local_setup_only")
            self.api("PUT", "/api/setup/rescan", {}, 405)
            with running(self.server.tunnel_listener(0, "hub.example.com", Mock())) as tunnel:
                for method, body in cases:
                    status, _, raw = request(tunnel.server_port, method, LAN, body, {"Host": "hub.example.com"})
                    self.assertEqual((status, json.loads(raw)["error"]), (403, "local_setup_only"))
            self.assertFalse(hub.require_encryption)
            hub.toggle_demo(True)
            for method, body in cases:
                self.assertEqual(self.api(method, body=body, status=403)["error"], "local_setup_only")

    def test_nodes_exact_utf8_limit_then_one_more_byte_rejected_before_replace(self):
        with self.running_hub() as hub:
            cfg = dict(hub.registry["hub"], require_encryption=True, listen="中")
            boundary = dict(hub.registry, hub=cfg)
            cfg["listen"] += "x" * ((1 << 20) - len(encode_json(boundary)))
            hub._save_registry(boundary)
            hub.registry = boundary
            before = hub.config.read_bytes()
            self.assertEqual(len(before), 1 << 20)
            self.assertEqual(json.loads(before), boundary)
            # JSON false is exactly one byte longer than true.
            with patch.object(gateway.tempfile, "NamedTemporaryFile") as temp:
                failure = self.api("PUT", body={"require_encryption": False}, status=413)
                self.assertEqual(failure["error"], "registry_too_large")
                self.assertIn("1 MiB", failure["message"])
                temp.assert_not_called()
            self.assertIs(hub.registry, boundary)
            self.assertTrue(hub.require_encryption)
            self.assertEqual(hub.config.read_bytes(), before)

    def test_strict_policy_stops_plain_lan_bootstrap_before_route_or_pair(self):
        pair, route = Mock(), Mock()
        with self.running_hub(pair=pair, lan_source_ip=route):
            self.api("PUT", body={"lan_pair_cidrs": CIDRS, "require_encryption": True})
            cases = ((False, 501, "optional_crypto_required"), (True, 403, "encryption_required"))
            for available, status, code in cases:
                with patch.object(gateway.aead, "is_available", return_value=available):
                    payload = {"tailscale_ip": "192.168.7.2", "code": "123456"}
                    self.assertEqual(self.api("POST", "/api/mesh/pair", payload, status)["error"], code)
                    with patch.object(remote.http.client, "HTTPConnection") as dial, self.assertRaises(AdapterError):
                        remote.pair_remote_node("192.168.7.2", 18090, "123456", {}, allowed_cidrs=CIDRS,
                                                require_encryption=True)
                    dial.assert_not_called()
            route.assert_not_called()
            pair.assert_not_called()

    def test_existing_and_new_connections_inherit_encryption_policy(self):
        node = peer()
        with self.running_hub() as hub, patch.object(hub, "_pump"):
            hub.registry = dict(hub.registry, nodes=[node])
            hub._connect(node)
            client = hub.remote[node["id"]]
            self.assertTrue(client._allow_v1())
            active = Mock(mesh_version=1)
            client._active.add(active)
            with patch.object(client, "store") as store:
                store.get.return_value = SimpleNamespace(version=1)
                self.api("POST", body={"require_encryption": True})
                store.revoke.assert_called_once()
            active.interrupt.assert_called_once()
            client._active.remove(active)
            self.assertFalse(client._allow_v1())
            hub._connect(dict(node, id="another"))
            self.assertFalse(hub.remote["another"]._allow_v1())

    def test_startup_diagnostics_are_scoped_and_do_not_echo_input(self):
        args = ["hub", "--isolated-token", "--data-dir", str(self.data)]
        unknown = sqlite3.OperationalError("private-input")
        unknown.sqlite_errorcode = None
        for error, expected in (
            (ValueError("newer database schema; private-input"), "invalid configuration"),
            (sqlite3.DatabaseError("file is not a database"), "corrupt or invalid"),
            (unknown, "cannot open Hub database"),
        ):
            with (patch.object(sys, "argv", args), patch.object(cli, "_run", side_effect=error),
                  redirect_stderr(StringIO()) as stderr, self.assertRaises(SystemExit) as result):
                cli.main()
            self.assertEqual(result.exception.code, 2)
            self.assertIn(expected, stderr.getvalue())
            for text in ("private-input", "too new", "missing Hub identity"):
                self.assertNotIn(text, stderr.getvalue())

    def test_startup_interrupt_is_quiet(self):
        with (patch.object(sys, "argv", ["hub"]), patch.object(cli, "_run", side_effect=KeyboardInterrupt),
              redirect_stderr(StringIO()) as stderr):
            self.assertIsNone(cli.main())
        self.assertEqual(stderr.getvalue(), "")

    def test_startup_identifies_newer_store_and_missing_paired_identity(self):
        args = ["hub", "--isolated-token", "--data-dir", str(self.data)]
        with (patch.object(sys, "argv", args), redirect_stderr(StringIO()) as stderr,
              patch.object(gateway, "StateStore", side_effect=ValueError("Database schema is newer than supported")),
              self.assertRaises(SystemExit)):
            cli.main()
        self.assertIn("version is too new", stderr.getvalue())
        registry = {"schema": 1, "hub": {"ingress_mode": "tailscale-direct"}, "nodes": [peer()]}
        (self.data / "nodes.json").write_bytes(encode_json(registry))
        with (patch.object(sys, "argv", args), redirect_stderr(StringIO()) as stderr,
              patch.object(gateway, "create_local_node", return_value=UnavailableNode()),
              patch.object(gateway, "current", side_effect=FileNotFoundError), self.assertRaises(SystemExit)):
            cli.main()
        self.assertIn("missing Hub identity", stderr.getvalue())


class HandshakeTests(unittest.TestCase):
    def test_chunk_exchange_keeps_version_positional_and_timeout_separate(self):
        client = remote.RemoteNode(peer(), "local", generate_keypair()[0])
        self.addCleanup(client.close)
        response = SimpleNamespace(status=200)
        with (patch.object(client, "_session", return_value=SimpleNamespace(version=1)),
              patch.object(remote, "sign_session_request", return_value={}),
              patch.object(client, "_exchange", return_value=nullcontext(response)) as exchange):
            with client._signed("POST", remote.PREFIX + "/drop/chunk", {}, b"chunk") as result:
                self.assertIs(result, response)
            self.assertEqual(exchange.call_args.args[4], 1)
            self.assertEqual(exchange.call_args.kwargs, {"timeout": 90, "pool": False})

    def test_prepared_v1_exchange_cannot_cross_a_policy_change(self):
        client = remote.RemoteNode(peer(), "local", generate_keypair()[0])
        self.addCleanup(client.close)
        client.set_require_encryption(True)
        with patch.object(remote, "_Connection") as dial, self.assertRaises(AdapterError) as failure:
            with client._exchange("GET", remote.PREFIX + "/status", None, None, 1):
                self.fail("unexpected plaintext response")
        dial.assert_not_called()
        self.assertEqual(failure.exception.code, "encryption_required")

    def test_strict_handshake_never_retries_v1_and_accepts_a_v2_session(self):
        client = remote.RemoteNode(peer(), "local", generate_keypair()[0], require_encryption=True)
        self.addCleanup(client.close)
        with (patch.object(remote.aead, "is_available", return_value=False) as available,
              patch.object(client, "_exchange") as exchange, patch.object(remote, "ClientHandshake") as handshake,
              patch.object(remote, "asdict", return_value={})):
            with self.assertRaises(AdapterError) as failure:
                client._handshake()
            self.assertEqual(failure.exception.code, "optional_crypto_required")
            exchange.assert_not_called()
            available.return_value = True
            exchange.return_value = nullcontext(SimpleNamespace(status=404))
            with self.assertRaises(AdapterError) as failure:
                client._handshake()
            self.assertEqual(failure.exception.code, "encryption_required")
            exchange.assert_called_once()
            self.assertTrue(exchange.call_args.args[1].endswith("/handshake/v2"))
            self.assertEqual(exchange.call_args.args[4], 2)
            self.assertEqual(exchange.call_args.kwargs, {})
            exchange.return_value = nullcontext(SimpleNamespace(status=200))
            with (patch.object(remote, "_media", return_value=remote.JSON),
                  patch.object(remote, "_bounded", return_value=b"{}"), patch.object(remote, "ServerHelloV2")):
                handshake.return_value.finish.return_value = SimpleNamespace(version=1)
                with self.assertRaises(AdapterError):
                    client._handshake()
                session = SimpleNamespace(version=2)
                handshake.return_value.finish.return_value = session
                self.assertIs(client._handshake()[1], session)
