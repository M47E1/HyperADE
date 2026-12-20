"""Cross-package contracts on an isolated Hub; no agent process or external peer."""

import io
import json
import os
import secrets
import unittest
from contextlib import ExitStack, redirect_stderr
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, RLock, Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError
from hyperade_hub_gateway import inbox_service
from hyperade_hub_gateway.approvals import ExternalApprovalStore
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
from hyperade_hub_gateway.remote import reply
from hyperade_hub_gateway.room_runner import RoomRunner, _Turn
from hyperade_hub_gateway.server import GatewayServer
from hyperade_loopback_auth import ENV_TOKEN
from hyperade_mcp_server import __main__ as cli
from hyperade_mcp_server.tools import HubClient, ToolError, ToolRegistry
from hyperade_mesh_auth import aead, format_public_key, generate_keypair


class LiveHub(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.home = self.root / "isolated-home"
        self.home.mkdir()
        stack.enter_context(patch.dict(os.environ, CODEX_HOME=str(self.home), HYPERADE_EXT_DIRS="",
                                       USERPROFILE=str(self.root), HOME=str(self.root),
                                       LOCALAPPDATA=str(self.root), XDG_STATE_HOME=str(self.root)))
        os.environ.pop(ENV_TOKEN, None)
        os.environ.pop("HYPERADE_ROOM_TOKEN", None)
        self.hub = Gateway(data_dir=self.root / "data", local_node=UnavailableNode())
        stack.callback(self.hub.close)
        self.server = stack.enter_context(GatewayServer(("127.0.0.1", 0), self.hub, token=secrets.token_hex(32)))
        worker = Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        stack.callback(worker.join, 2)
        stack.callback(self.server.shutdown)
        self.client = HubClient(port=self.server.server_port, token=self.server.token, timeout=5)


class RoomMcpTests(LiveHub):
    def setUp(self):
        super().setUp()
        runner = self.hub.room_runner
        room = runner.create({"title": "Review", "mode": "divide"}, True)
        self.message = runner.message(room["id"], "Review café\n第二行", owner=True)["message"]
        seat = runner.add_seat(room["id"], {"node_id": self.hub.local_id, "adapter_id": "codex", "workspace_id": "ws",
                                            "permission_tier": "read_only", "nickname": "reader"}, True)
        status, view = self.client.request_json("GET", "/api/rooms/" + room["id"])
        self.assertEqual(status, 200)
        room = view["room"]
        self.turn = _Turn(room, seat, "root", "review", True, node=Mock(spec=EmbeddedNode))
        self.addCleanup(runner._revoke, self.turn)
        launch = runner._issue(self.turn)
        self.argv = list(launch.mcp_args())
        self.assertNotIn("rmtok-", json.dumps(self.argv))
        self.assertNotIn(self.server.token, json.dumps(self.argv))
        if "mcp" in self.argv:  # Strip only the top-level HyperADE command, not its arguments.
            self.argv = self.argv[self.argv.index("mcp") + 1:]

    def start_registry(self, argv):
        registries = []

        def capture(hub, **options):
            registry = ToolRegistry(hub, **options)
            registries.append(registry)
            return registry

        # Supply the synthetic Hub credential in memory. Keep the real CLI,
        # private seat file, registry, verified HTTP connection and broker.
        with (patch.object(cli, "HubClient", partial(HubClient, token=self.server.token)),
              patch.object(cli, "ToolRegistry", capture), patch.object(cli, "serve_stdio") as stdio):
            self.assertEqual(cli.main(argv), 0)
            stdio.assert_called_once()
        return registries[0]

    def test_launch_cli_verified_room_only_and_revocation(self):
        args = cli.build_parser().parse_args(self.argv)
        self.assertTrue(args.room_only)
        self.assertEqual((args.hub_host, args.hub_port), self.server.server_address)
        self.assertEqual(Path(args.room_token_file), self.turn.token_file)
        self.assertEqual((args.seat_epoch, args.room_epoch), (self.turn.seat["epoch"], self.turn.room["epoch"]))
        self.assertIsNone(args.token_file)
        broker = self.hub.room_broker
        with (patch("hyperade_mcp_server.tools.current", side_effect=AssertionError("shared credential")),
              patch.object(broker, "call", wraps=broker.call) as call):
            registry = self.start_registry(self.argv)
            self.assertEqual({t["name"] for t in registry.list_tools()},
                             {"hyperade_room_" + op for op in ("peers", "send", "read", "wait", "work")})
            result = registry.call("hyperade_room_peers", {})
            self.assertEqual([s["seat_id"] for s in result["peers"]], [self.turn.seat["id"]])
            self.assertEqual(call.call_args.kwargs["seat_epoch"], str(args.seat_epoch))
            self.assertEqual(call.call_args.kwargs["room_epoch"], str(args.room_epoch))
            public = json.dumps([self.argv, call.call_args.args[2], result, registry.list_tools()])
            self.assertNotIn("rmtok-", public)
            self.assertNotIn(self.server.token, public)
            self.assertNotIn("HYPERADE_ROOM_TOKEN", os.environ)
            self.assertNotIn(ENV_TOKEN, os.environ)
            self.assertEqual(list(self.home.iterdir()), [])
            with self.assertRaises(ToolError) as denied:
                registry.call("hyperade_list_nodes", {})
            self.assertEqual(denied.exception.status, 403)
            self.assertEqual(call.call_count, 1)
            page = registry.call("hyperade_room_read", {"msg_id": self.message["id"]})
            self.assertEqual(page["text"], "Review café\n第二行")
            self.assertFalse(page["has_more"])
            self.hub.room_runner._revoke(self.turn)
            self.assertFalse(Path(args.room_token_file).exists())
            with self.assertRaises(ToolError) as revoked:
                registry.call("hyperade_room_peers", {})
            self.assertEqual(revoked.exception.code, "invalid_room_token")

    def test_each_stale_epoch_is_rejected_by_the_broker(self):
        for flag in ("--seat-epoch", "--room-epoch"):
            with self.subTest(flag=flag):
                argv = self.argv.copy()
                index = argv.index(flag) + 1
                argv[index] = str(int(argv[index]) + 1)
                registry = self.start_registry(argv)
                with self.assertRaises(ToolError) as stale:
                    registry.call("hyperade_room_peers", {})
                self.assertEqual(stale.exception.status, 409)

    def test_embedded_dispatch_separates_launch_from_json_and_preserves_negative_receipt(self):
        node = self.turn.node
        node.request.side_effect = [
            reply([{"id": "ws", "path": str(self.root)}]),
            reply({"error": "thread_busy", "executed": True, "action_completed": False}, 409),
        ]
        path = f"/api/rooms/{self.turn.room['id']}/message"
        with patch.object(self.hub, "local", node):
            status, result = self.client.request_json("POST", path, body={"body": "@reader review café"})
        self.assertEqual(status, 409)
        self.assertIs(result["executed"], True)
        self.assertIs(result["action_completed"], False)
        self.assertEqual(node.request.call_count, 2)
        call = node.request.call_args
        self.assertTrue(call.args[1].endswith("/turns"))
        body = json.loads(call.args[3])
        self.assertEqual(set(body), {"workspace_id", "request_id", "prompt"})
        self.assertIn("@reader review café", body["prompt"])
        argv = list(call.kwargs["room_mcp"].mcp_args())
        self.assertIn("--room-only", argv)
        public = json.dumps([body, call.args[2], argv, result])
        self.assertNotIn("rmtok-", public)
        self.assertNotIn(self.server.token, public)
        self.assertNotIn("HYPERADE_ROOM_TOKEN", os.environ)
        self.assertFalse(Path(argv[argv.index("--room-token-file") + 1]).exists())
        status, view = self.client.request_json("GET", "/api/rooms/" + self.turn.room["id"])
        self.assertEqual((status, view["room"]["status"]), (200, "paused"))

    def test_stop_busy_is_retryable_only_without_completion_evidence(self):
        turn = self.turn
        turn.node.app = SimpleNamespace(instance_id="local-instance")
        turn.receipt = {"thread_id": "review", "turn_seq": 7}
        turn.generation = self.hub._node_generation(self.hub.local_id)
        with patch.object(self.hub, "local", turn.node):
            for executed in (True, False):
                turn.node.request.return_value = reply({"error": "thread_busy", "executed": executed}, 409)
                self.assertIs(self.hub.room_runner._stop([turn], retry=True), executed)
        self.assertEqual(turn.node.request.call_count, 2)

    def test_conflicting_cli_never_starts_or_echoes_secrets(self):
        for extra in (["--allow-spawn"], ["--http", "127.0.0.1:0"], ["--room-epoch", "2"]):
            output = io.StringIO()
            with (self.subTest(extra=extra), redirect_stderr(output),
                  patch.object(cli, "serve_stdio") as stdio, patch.object(cli, "serve_http") as http):
                self.assertEqual(cli.main(self.argv + extra), 2)
                stdio.assert_not_called()
                http.assert_not_called()
                self.assertNotIn("rmtok-", output.getvalue())
                self.assertNotIn(self.server.token, output.getvalue())


class ReceiptTests(unittest.TestCase):
    def test_negative_receipt_preserves_boolean_evidence_not_remote_message(self):
        for flag in ("executed", "action_completed"):
            with self.subTest(flag=flag), self.assertRaises(AdapterError) as caught:
                RoomRunner._result(reply({"error": "not_found", "session_missing": True, flag: True,
                                          "message": "private detail"}, 404))
            error = caught.exception
            self.assertIs(getattr(error, flag), True)
            self.assertEqual((error.status, error.code), (404, "session_not_found"))
            self.assertNotIn("private detail", str(error))
        data = {"executed": False, "action_completed": True, "value": "café"}
        self.assertEqual(RoomRunner._result(reply(data, 201)), data)

    def test_completed_worktree_conflict_never_creates_a_second_branch(self):
        runner = RoomRunner(Mock(lock=RLock()))
        self.addCleanup(runner._workers.shutdown)
        self.addCleanup(runner._callbacks.shutdown)
        seat = dict(id="s", node_id="peer", room_id="room", nickname="worker", epoch=1, workspace_id="ws",
                    permission_tier="ask", worktree_task_id=None)
        turn = _Turn({"id": "room"}, seat, "root", "review", True, node=Mock())
        for flags, retry in (({"action_completed": True}, False), ({"executed": True}, False),
                             ({"action_completed": "true", "executed": 1}, True), ({"executed": False}, True)):
            with (self.subTest(flags=flags), ExitStack() as claims,
                  patch.object(runner, "_route", return_value=(turn.node, "target"))):
                turn.node.request.reset_mock()
                turn.node.request.side_effect = [reply({"error": "git_failed", **flags}, 409),
                                                 reply({"error": "denied"}, 403)]
                with self.assertRaises(AdapterError):
                    runner._workspace(turn, claims)
                self.assertEqual(turn.node.request.call_count, 2 if retry else 1)


class MeshTests(LiveHub):
    def setUp(self):
        super().setUp()
        self.request = {"tailscale_ip": "100.64.0.2", "port": 18090, "code": "012345"}
        self.peer = {"id": "peer", "name": "Reader", "tailscale_ip": "100.64.0.2", "port": 18090,
                     "public_key": format_public_key(generate_keypair()[1])}
        self.hub.discover = lambda peers: {"tailscale_available": True, "self": {"tailscale_ip": "100.64.0.1"},
                                           "peers": []}
        self.hub.pair = Mock(return_value=self.peer)

    def pair(self):
        # Exercise real registry, generation and client creation, but never contact a peer.
        with patch.object(self.hub, "_pump", return_value=None):
            status, _, raw = self.hub.pair_node(self.request)
        return status, json.loads(raw)

    def test_pair_and_unpair_disk_io_release_readers_and_reserve_generation(self):
        hub = self.hub
        save = hub._save_registry
        observed = []

        def persist(registry):
            def reader():
                with hub.lock, hub.ephemeral.cv:
                    observed.append((hub._node_generation("peer"), hub._peek_node("peer")))

            thread = Thread(target=reader, daemon=True)
            thread.start()
            thread.join(2)
            self.assertFalse(thread.is_alive(), "Hub readers blocked by registry persistence")
            save(registry)

        with patch.object(hub, "_save_registry", persist):
            status, result = self.pair()
            self.assertEqual(status, 201)
            self.assertEqual(result["peer"], self.peer)
            self.assertEqual(result["handshake_status"], "saved")
            self.assertIsNone(result["handshake_error"])
            first = hub._node_generation("peer")
            self.assertTrue(first)
            with patch.object(hub.remote["peer"], "revoke", return_value=True):
                status, _, raw = hub.unpair_node("peer")
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(raw)["remote_revoked"])
            self.assertEqual(json.loads(hub.config.read_bytes())["nodes"], [])
            self.assertEqual(self.pair()[0], 201)
            self.assertNotEqual(hub._node_generation("peer"), first)
        self.assertEqual(observed, [(None, None)] * 3)

    def test_failed_registry_write_never_publishes_and_can_retry(self):
        hub = self.hub
        with patch.object(hub, "_save_registry", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.pair()
        self.assertFalse(hub._peers())
        self.assertNotIn("peer", hub.remote)
        self.assertNotIn("peer", hub._mesh_generations)
        self.assertEqual(self.pair()[0], 201)
        with (patch.object(hub, "_save_registry", side_effect=OSError("disk full")),
              patch.object(hub.remote["peer"], "revoke", return_value=False), self.assertRaises(OSError)):
            hub.unpair_node("peer")
        self.assertIsNone(hub._node_generation("peer"))
        self.assertIsNone(hub._peek_node("peer"))
        self.assertEqual(hub.unpair_node("peer")[0], 200)
        self.assertNotIn("peer", hub._pending_mesh_cleanup)

    def test_mutual_registration_and_reverse_revoke_do_not_pin_hub_readers(self):
        hub = self.hub
        host = SimpleNamespace(server_address=("100.64.0.1", 18090))
        remote = dict(self.peer, id="other-hub", public_key=format_public_key(generate_keypair()[1]))
        save = hub._save_registry

        def persist(registry):
            thread = Thread(target=hub.state, daemon=True)
            thread.start()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            save(registry)

        with (patch.object(hub, "_host_server", host), patch.object(hub, "_pump", return_value=None),
              patch.object(hub, "_save_registry", persist)):
            reverse = hub.on_mutual_pair(self.peer, remote)
            self.assertEqual(hub._peers()[0]["hub_id"], reverse["id"])
            client = hub.remote["peer"]
            with patch.object(client, "revoke") as revoke:
                hub.on_peer_revoked("other-hub")
                revoke.assert_not_called()
            self.assertTrue(client.stopped.is_set())
            self.assertEqual(hub._peers(), [])

    def test_stale_commit_does_not_erase_a_later_generation(self):
        hub = self.hub
        save = hub._save_registry

        def supersede(registry):
            save(registry)
            if registry["nodes"]:
                with hub.lock:
                    hub._mesh_generations["peer"] = "new-generation"

        with patch.object(hub, "_save_registry", supersede), self.assertRaises(AdapterError) as stale:
            self.pair()
        self.assertEqual(stale.exception.code, "pairing_interrupted")
        self.assertEqual(hub._mesh_generations["peer"], "new-generation")
        self.assertNotIn("peer", hub.remote)
        self.assertFalse(json.loads(hub.config.read_bytes())["nodes"])

    def test_state_reports_actual_connection_not_just_a_pair_receipt(self):
        def snapshot():
            status, data = self.client.request_json("GET", "/api/mesh/state")
            self.assertEqual(status, 200)
            self.assertIs(data["crypto_available"], False)
            return next(row for row in data["nodes"] if row["id"] == "peer")

        with patch.object(aead, "is_available", return_value=False):
            self.assertIs(self.hub.discover_nodes()["crypto_available"], False)
            self.assertEqual(self.pair()[0], 201)
            node = self.hub.remote["peer"]
            self.assertEqual(snapshot()["handshake_status"], "saved")

            def rejected(_since):
                node.stopped.set()
                raise AdapterError(502, "encryption_required", "private address")

            self.hub._pump("peer", rejected, node)
            failed = snapshot()
            self.assertEqual((failed["handshake_status"], failed["handshake_error"]), ("failed", "encryption_required"))
            self.assertNotIn("private address", json.dumps(failed))
            node.stopped.clear()
            node._set_connected(True)
            online = snapshot()
            self.assertTrue(online["online"])
            self.assertEqual(online["handshake_status"], "connected")
            self.assertIsNone(online["handshake_error"])
            node._set_connected(False)
            self.assertEqual(snapshot()["handshake_status"], "saved")

    def test_failed_pair_only_exposes_public_codes(self):
        for code in ("optional_crypto_required", "encryption_required", "internal_secret"):
            with self.subTest(code=code), patch.object(aead, "is_available", return_value=True):
                self.hub.pair.side_effect = AdapterError(502, code, "internal_secret 10.1.2.3")
                status, data = self.pair()
                self.assertEqual(status, 502)
                self.assertIs(data["crypto_available"], True)
                self.assertEqual(data["handshake_status"], "failed")
                expected = code if code != "internal_secret" else "handshake_failed"
                self.assertEqual((data["error"], data["handshake_error"]), (expected, expected))
                self.assertNotIn("internal_secret", json.dumps(data))
                self.assertNotIn("10.1.2.3", json.dumps(data))
                self.assertFalse(self.hub._peers())


class ApprovalTests(LiveHub):
    def create_approval(self):
        return self.client.request_json("POST", "/api/approvals/external", body={
            "client_id": "ext-" + secrets.token_hex(12), "title": "Publish", "summary": "café", "risk_level": "high",
        })

    def test_room_approval_after_execution_reconciles_instead_of_redispatching(self):
        hub = self.hub
        seat = {"node_id": "peer", "adapter_id": "codex"}
        target = "threads/review/approve"

        def forward(item, decision, reason, answer):
            return hub.room_runner._request(seat, "POST", target, {"decision": decision}, node=node)

        for index, flags in enumerate(({"executed": True}, {"action_completed": True, "executed": False},
                                       {"executed": False}, {"executed": "true"})):
            node = Mock()
            node.request.return_value = reply({"error": "thread_busy", **flags}, 409)
            item = hub.record_decision(source="room", kind="approval", thread_id="review",
                                       request_id=f"decision-{index}", handler=forward, **seat)
            with self.subTest(flags=flags), patch.object(hub.room_runner, "_route", return_value=(node, target)):
                status, _, raw = hub.resolve_decision(item["id"], "accept")
                result = json.loads(raw)
                if index < 2:
                    self.assertEqual((status, result["status"]), (503, "needs_reconcile"))
                    self.assertIs(result["action_completed"], True)
                    hub.resolve_decision(item["id"], "accept")
                    node.request.assert_called_once()
                else:
                    self.assertEqual((status, result["status"]), (409, "pending"))
                    hub.cancel_decision(item["id"])

    def test_cancel_during_notice_preparation_suppresses_stale_dispatch(self):
        sanitize = inbox_service.sanitize_approval_payload
        revoked = Event()
        finished = Event()
        notices = []

        def revoke(payload):
            if "approval_id" in payload and not revoked.is_set():
                if self.hub.approvals.cancel(payload["approval_id"])["status"] == "cancelled":
                    revoked.set()
            return sanitize(payload)

        publish = self.hub._publish_approval

        def observe(item, **options):
            try:
                publish(item, **options)
            finally:
                if options.get("notify"):
                    finished.set()

        with (patch.object(inbox_service, "sanitize_approval_payload", revoke),
              patch.object(self.hub.notify_store, "dispatch_event", notices.append)):
            # Use the server's canonical approval ID and a fresh authority callback.
            old = self.hub.approvals
            self.hub.approvals = ExternalApprovalStore(on_change=observe, paused=False)
            old.close()
            status, _ = self.create_approval()
            self.assertEqual(status, 201)
            self.assertTrue(finished.wait(3))
            self.assertTrue(revoked.is_set())
            self.assertFalse([e for e in notices if e["type"] == "turn.approval_required"])

    def test_pending_notice_keeps_safe_summary_and_risk(self):
        sent = Event()
        notices = []

        def dispatch(event):
            if event["type"] == "turn.approval_required":
                notices.append(event["payload"])
                sent.set()

        with patch.object(self.hub.notify_store, "dispatch_event", dispatch):
            status, result = self.create_approval()
            self.assertEqual(status, 201)
            self.assertTrue(sent.wait(3))
            self.assertEqual(notices[0]["approval_id"], result["id"])
            self.assertEqual((notices[0]["title"], notices[0]["summary"]), ("[HIGH] Publish", "café"))
