"""Isolated onboarding tests; no Tailscale interface or production port is used."""

import errno
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from email.message import Message
from ipaddress import ip_address, ip_network
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError
from hyperade_artifact_sandbox.policy import sensitive_segment
from hyperade_hub_gateway.extensions import _trusted_sddl
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
from hyperade_hub_gateway.server import GatewayServer, Handler
from hyperade_hub_gateway.setup import SETUP_LIMIT, SetupStore, validate_setup
from hyperade_loopback_auth.fs import private_directory, read_private, write_private
from hyperade_mesh_auth import ClientHandshake, ServerHello, SessionStore, parse_public_key
from hyperade_node_agent import NodeApp, NodeServer
from hyperade_protocol import ADAPTER_IDS, DEFAULT_ALLOWED_CIDRS
from hyperade_protocol.listeners import BorrowedListener
from test_hub_gateway import TOKEN, directory_link, request, running

IP = "100.64.2.10"
DISCOVERY = {"self": {"online": True, "tailscale_ip": IP}, "peers": []}
CUSTOM = {"id": "extra", "display_name": "Extra", "command": "extra-cli", "args": ["--acp", "--token=fixture"]}


class OnboardingPolicyTests(unittest.TestCase):
    def test_fresh_setup_never_invokes_private_reader_for_absent_legacy_file(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SetupStore(Path(folder))
            with patch("hyperade_hub_gateway.setup.private_directory", side_effect=FileNotFoundError), \
                    patch("hyperade_hub_gateway.setup.read_private") as read:
                self.assertEqual(store.load(), validate_setup({}))
                read.assert_not_called()

    def test_qr_prefers_active_secondary_for_its_endpoint_only(self):
        hub = Gateway.__new__(Gateway)
        hub.demo_mode, hub.bound_host, hub.port = False, "127.0.0.1", 19091
        hub.ingress, hub.networks = "tailscale-direct", tuple(map(ip_network, DEFAULT_ALLOWED_CIDRS))
        hub._primary = SimpleNamespace(loopback_only=True)
        hub._mobile_server = SimpleNamespace(server_address=(IP, hub.port))
        hub._setup = validate_setup({"mobile_tailscale": {"enabled": True}})
        hub._mobile_error = hub._setup_error = None
        for host in (None, IP):
            with self.subTest(host=host):
                qr = hub._onboarding_qr(host)
                self.assertEqual((qr["host"], qr["bound_host"], qr["tailscale_ip"]), (IP, IP, IP))
                self.assertTrue(qr["reachable_from_phone"])
                self.assertEqual(qr["warnings"], [])
        loopback = hub._onboarding_qr("127.0.0.1")
        self.assertEqual(loopback["bound_host"], "127.0.0.1")
        self.assertFalse(loopback["reachable_from_phone"])
        hub.networks = tuple(map(ip_network, ("127.0.0.0/8", "100.64.2.11/32")))
        self.assertTrue(hub._onboarding_qr(IP)["reachable_from_phone"])
        self.assertIn("source IP", " ".join(hub._onboarding_qr(IP)["warnings"]))
        hub._mobile_server = None
        self.assertFalse(hub._onboarding_qr(IP)["reachable_from_phone"])
        hub.bound_host = IP
        self.assertTrue(hub._onboarding_qr(IP)["reachable_from_phone"])

    def test_mobile_listener_intersects_admin_allowlist_and_tailnet(self):
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(borrowed=True, listener_closed=Event(), server_port=19091)
        handler.connection = Mock()
        handler.connection.getsockname.return_value = IP, 19091
        handler.headers = Message()
        handler.headers["Host"] = f"{IP}:19091"
        hub = SimpleNamespace(ingress="tailscale-direct", networks=tuple(map(ip_network, (
            "127.0.0.0/8", "100.64.2.11/32", "192.168.1.0/24",
        ))))
        for address, allowed in (("100.64.2.11", True), ("::ffff:100.64.2.11", True),
                                 ("100.64.2.12", False), ("192.168.1.7", False), ("127.0.0.1", False)):
            with self.subTest(address=address):
                handler.client_address = address, 1
                self.assertEqual(handler._ingress(hub) is not None, allowed)
        handler.client_address = "100.64.2.11", 1
        hub.networks = ()
        self.assertIsNone(handler._ingress(hub))

    def test_sddl_accepts_admin_alias_and_owner_rights(self):
        admin_sid = "S-1-5-21-100-200-300-500"
        actual_form = "O:LAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)"
        self.assertTrue(_trusted_sddl(actual_form, admin_sid))
        self.assertTrue(_trusted_sddl(f"O:{admin_sid}D:P(A;;FA;;;S-1-3-4)", admin_sid))
        self.assertTrue(_trusted_sddl("O:BAD:P(A;;FA;;;LA)(A;;FR;;;BU)", admin_sid))
        self.assertTrue(_trusted_sddl("O:S-1-5-32-544D:P(A;;FA;;;S-1-5-18)", admin_sid))

    def test_sddl_rejects_owner_rights_for_untrusted_owner_and_nonprivileged_writes(self):
        admin_sid = "S-1-5-21-100-200-300-500"
        for owner in ("BU", "S-1-5-21-100-200-300-1001", "OW", "S-1-3-4"):
            for rights_sid in ("OW", "S-1-3-4"):
                with self.subTest(owner=owner, rights_sid=rights_sid):
                    self.assertFalse(_trusted_sddl(f"O:{owner}D:P(A;;FA;;;{rights_sid})", admin_sid))
        for trustee in ("WD", "AU", "BU", "S-1-1-0", "S-1-5-11", "S-1-5-32-545"):
            with self.subTest(trustee=trustee):
                dacl = f"O:LAD:P(A;;FA;;;OW)(A;;FW;;;{trustee})"
                self.assertFalse(_trusted_sddl(dacl, admin_sid))

    def test_schema_cidr_and_pairing_clock_without_listeners(self):
        from hyperade_mesh_auth import PairingCodeManager, format_public_key, generate_keypair
        from hyperade_protocol.listeners import tailnet_ipv4

        self.assertEqual(validate_setup({})["host_node"], {"enabled": False, "port": 18090})
        self.assertEqual(validate_setup({"custom_acp": [CUSTOM]})["custom_acp"], [CUSTOM])
        custom = dict(CUSTOM, id="gemini")
        self.assertEqual(validate_setup({"custom_acp": [custom]})["custom_acp"], [custom])
        from hyperade_adapter_acp import load_custom_acp_presets
        self.assertEqual(load_custom_acp_presets(json.dumps([custom, CUSTOM])),
                         [dict(row, args=tuple(row["args"])) for row in (custom, CUSTOM)])
        with self.assertRaises(ValueError):
            validate_setup({"custom_acp": [dict(CUSTOM, id="gemini-cli")]})
        for invalid in ({"ext_dirs": ["relative"]}, {"host_node": {"enabled": 1}},
                        {"mobile_tailscale": {"extra": False}}, {"custom_acp": [dict(CUSTOM, args=["--x;echo"])]}):
            with self.assertRaises(ValueError):
                validate_setup(invalid)
        for ip in ("127.0.0.1", "0.0.0.0", "100.128.0.1", "192.168.1.1", "fd7a:115c:a1e0::2"):
            self.assertIsNone(tailnet_ipv4(ip))
            with self.assertRaises(ValueError):
                NodeServer(Mock(), ip, 18090, owns_app=False)
        self.assertEqual(tailnet_ipv4(IP), IP)
        self.assertTrue(sensitive_segment("Setup.JSON"))
        now = Mock(return_value=100.0)
        pairing = PairingCodeManager("host-a", "A", format_public_key(generate_keypair()[1]), clock=now)
        first = pairing.issue()
        now.return_value = 159.0
        self.assertEqual(pairing.active().expires_in, 1)
        now.return_value = 160.0
        self.assertIsNone(pairing.active())
        self.assertNotEqual(first.code, pairing.issue().code)
        pairing.cancel()
        self.assertIsNone(pairing.active())


class SetupOnboardingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name).resolve()

    def hub(self, *, app=True, **kwargs):
        node = EmbeddedNode(NodeApp(data_dir=self.data / "node", adapters={}, embedded=True)) if app else UnavailableNode()
        hub = Gateway(data_dir=self.data, local_node=node, discover=Mock(return_value=DISCOVERY), **kwargs)
        self.addCleanup(hub.close)
        return hub

    def test_private_setup_schema_atomic_persistence_and_denylist(self):
        store = SetupStore(self.data)
        self.assertEqual(store.load()["host_node"], {"enabled": False, "port": 18090})
        value = store.save({"custom_acp": [CUSTOM], "mobile_tailscale": {"enabled": True}})
        self.assertEqual(json.loads(read_private(store.path, max_bytes=SETUP_LIMIT)), value)
        if os.name != "nt":
            self.assertEqual(store.path.stat().st_mode & 0o777, 0o600)
        for invalid in (
            {"other": []}, {"custom_acp": [CUSTOM, CUSTOM]}, {"custom_acp": [dict(CUSTOM, id="codex")]},
            {"custom_acp": [dict(CUSTOM, command="runner && echo bad")]},
            {"custom_acp": [dict(CUSTOM, command="relative/runner")]},
            {"custom_acp": [dict(CUSTOM, args=["--a|b"])]}, {"ext_dirs": ["relative"]},
            {"host_node": {"port": 80}}, {"mobile_tailscale": {"enabled": 1}},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                store.save(invalid)
        with patch("hyperade_hub_gateway.setup.write_private", side_effect=OSError):
            with self.assertRaises(OSError):
                store.save({})
        self.assertEqual(store.load(), value)
        self.assertFalse(list(self.data.glob(".token-*")))
        self.assertTrue(sensitive_segment("SETUP.json"))
        self.assertTrue(sensitive_segment(".HYPERADE-PRIVATE"))
        self.assertFalse(sensitive_segment("setup-example.json"))
        write_private(store.path, b" " * (SETUP_LIMIT + 1))
        with self.assertRaises(ValueError):
            store.load()
        write_private(store.path, b'{"ext_dirs":[],"ext_dirs":[]}')
        with self.assertRaises(ValueError):
            store.load()

    def test_setup_legacy_read_then_private_location_takes_precedence(self):
        store = SetupStore(self.data)
        write_private(store.legacy_path, b'{"host_node":{"enabled":true}}')
        self.assertTrue(store.load()["host_node"]["enabled"])
        store.save({"mobile_tailscale": {"enabled": True}})
        self.assertEqual(store.path.parent.name, ".hyperade-private")
        self.assertEqual(store.load()["host_node"]["enabled"], False)
        self.assertTrue(store.load()["mobile_tailscale"]["enabled"])
        self.assertEqual(read_private(store.legacy_path, max_bytes=SETUP_LIMIT),
                         b'{"host_node":{"enabled":true}}')

    def test_legacy_acp_conflicts_survive_setup_edits_and_can_be_resolved(self):
        store = SetupStore(self.data)
        for aid in ADAPTER_IDS:
            invalid = {"custom_acp": [dict(CUSTOM, id=aid)]}
            with self.subTest(aid=aid), self.assertRaises(ValueError):
                validate_setup(invalid)
            with self.assertRaises(ValueError):
                store.save(invalid)
        conflicts = [dict(CUSTOM, id=aid, command="legacy-" + aid, args=["--acp", aid])
                     for aid in ("goose", "auggie", "cline", "copilot", "claude-acp")]
        public = [dict(id=r["id"], display_name="Extra", command=r["command"], source="setup") for r in conflicts]
        raw = json.dumps(dict(custom_acp=[*conflicts, CUSTOM], host_node={"port": 19090})).encode()
        write_private(store.legacy_path, raw)
        self.assertEqual(store.load()["custom_acp"], [CUSTOM])
        self.assertEqual(store.custom_acp_conflicts, conflicts)
        with patch.object(NodeApp, "_discover_adapters"), patch.object(NodeApp, "_schedule_probes"), \
                patch("hyperade_node_agent.discovery._locate", return_value=(False, "not_in_path")), \
                patch("hyperade_hub_gateway.onboarding.running_wsl_distros", return_value=[]):
            with closing(Gateway(data_dir=self.data)) as hub:
                state = hub.setup_state()
                self.assertNotIn("error", state)
                self.assertEqual(state["host_node"]["port"], 19090)
                self.assertEqual(state["custom_acp_conflicts"], public)
                self.assertEqual(hub.setup_store.custom_acp_conflicts, conflicts)
                self.assertEqual(hub.local.app._custom_acp, [CUSTOM])
                self.assertEqual([r["id"] for r in state["custom_acp"] if r.get("conflict")],
                                 [r["id"] for r in conflicts])
                self.assertFalse(store.path.exists())
                hub._save_setup(host_node={"port": 19091})
                with self.assertRaises(ValueError):
                    hub.setup_custom_acp(dict(action="add", **conflicts[0]))
                renamed = dict(conflicts[0], id="my-goose")
                hub.setup_custom_acp(dict(action="add", **renamed))
                result = hub.setup_custom_acp(dict(action="remove", id="goose"))
                self.assertEqual(result["custom_acp_conflicts"], public[1:])
            with closing(Gateway(data_dir=self.data)) as hub:
                self.assertEqual(hub.setup_state()["custom_acp_conflicts"], public[1:])
                self.assertEqual(hub.setup_store.custom_acp_conflicts, conflicts[1:])
                for row in conflicts[1:]:
                    hub.setup_custom_acp(dict(action="remove", id=row["id"]))
                self.assertEqual(hub.setup_state()["custom_acp_conflicts"], [])
        self.assertEqual(store.load()["custom_acp"], [CUSTOM, renamed])
        self.assertEqual(store.custom_acp_conflicts, [])
        self.assertNotIn("custom_acp_conflicts", json.loads(store.path.read_bytes()))
        self.assertEqual(store.legacy_path.read_bytes(), raw)

    def test_acp_conflicts_are_redacted_and_resolved_by_record_from_either_route(self):
        store = SetupStore(self.data)
        node_path = self.data / "local-node" / "agent-config.json"
        goose = dict(CUSTOM, id="goose", command="setup-goose")
        cline = dict(CUSTOM, id="cline")
        copies = [dict(CUSTOM, id=aid) for aid in ("auggie", "copilot")]
        setup_rows = [goose, cline, *copies]
        node_rows = [dict(goose, command="node-goose"), dict(cline, args=["--node-secret"]), *copies]
        node_custom = dict(CUSTOM, id="node-extra")
        with private_directory(store.path.parent, create=True):
            write_private(store.path, json.dumps(dict(custom_acp=[CUSTOM, *setup_rows])).encode())
        write_private(node_path, json.dumps(dict(adapter_paths={}, custom_acp=[node_custom, *node_rows])).encode())
        setup, node = "/api/setup", "/api/nodes/local/agents"

        def api(path, payload=None, expected=200):
            code, _, raw = request(srv.server_port, "GET" if payload is None else "POST", path, payload)
            self.assertEqual(code, expected, raw)
            for marker in (b'"args"', b"fixture", b"node-secret"):
                self.assertNotIn(marker, raw)
            return json.loads(raw)

        def remove(root, aid, expected=200, **options):
            return api(root + "/custom-acp", dict(action="remove", id=aid, **options), expected)

        with patch.object(NodeApp, "_discover_adapters"), patch.object(NodeApp, "_schedule_probes"), \
                patch("hyperade_node_agent.discovery._locate", return_value=(False, "not_in_path")), \
                patch("hyperade_hub_gateway.onboarding.running_wsl_distros", return_value=[]):
            with running(GatewayServer(("127.0.0.1", 0), Gateway(data_dir=self.data), token=TOKEN)) as srv:
                for path in (setup + "/state", node + "/setup"):
                    state = api(path)
                    self.assertCountEqual([(r["id"], r["source"], r["command"]) for r in state["custom_acp_conflicts"]],
                                          [("goose", "setup", "setup-goose"), ("goose", "node", "node-goose"),
                                           ("cline", "setup", "extra-cli"), ("cline", "node", "extra-cli"),
                                           ("auggie", "both", "extra-cli"), ("copilot", "both", "extra-cli")])
                    self.assertEqual(len([r for r in state["custom_acp"] if r.get("conflict")]), 6)
                original = store.path.read_bytes(), node_path.read_bytes()
                for root in (node, setup):
                    for aid in ("goose", "cline"):
                        self.assertEqual(remove(root, aid, 409)["error"], "ambiguous_acp_conflict")
                self.assertEqual((store.path.read_bytes(), node_path.read_bytes()), original)
                app = srv.gateway.local.app
                self.assertNotIn("setup-goose", json.dumps(app.setup_state(remote=True)))
                with self.assertRaises(AdapterError) as blocked:
                    app.update_custom_acp(dict(action="remove", id="auggie"), remote=True)
                self.assertEqual(blocked.exception.status, 403)
                with patch("hyperade_hub_gateway.setup.write_private", side_effect=OSError):
                    self.assertEqual(remove(node, "auggie", 503)["error"], "setup_write_failed")
                self.assertEqual(app._custom_acp_conflicts, node_rows)
                self.assertEqual(json.loads(node_path.read_bytes())["custom_acp_conflicts"], node_rows)
                self.assertEqual(store.path.read_bytes(), original[0])
                remove(node, "auggie")
                remove(setup, "copilot", source="both")
                remove(node, "goose", source="setup")
                remove(setup, "cline", source="node")
                self.assertEqual(store.load()["custom_acp"], [CUSTOM])
                self.assertEqual(store.custom_acp_conflicts, [cline])
                self.assertEqual(json.loads(node_path.read_bytes()), dict(
                    adapter_paths={}, custom_acp=[node_custom], custom_acp_conflicts=[node_rows[0]]))

            with running(GatewayServer(("127.0.0.1", 0), Gateway(data_dir=self.data), token=TOKEN)) as srv:
                for path in (setup + "/state", node + "/setup"):
                    self.assertCountEqual([(r["id"], r["source"]) for r in api(path)["custom_acp_conflicts"]],
                                          [("goose", "node"), ("cline", "setup")])
                remove(node, "cline")
                remove(setup, "goose")
                for path in (setup + "/state", node + "/setup"):
                    self.assertEqual(api(path)["custom_acp_conflicts"], [])
            with closing(Gateway(data_dir=self.data)) as hub:
                self.assertEqual(hub.setup_state()["custom_acp_conflicts"], [])
                self.assertEqual(hub._setup["custom_acp"], [CUSTOM])
                self.assertEqual(hub.local.app._custom_acp, [node_custom])

    def test_acp_display_ids_support_existing_remove_buttons_without_source(self):
        setup, node = "/api/setup", "/api/nodes/local/agents"
        store = SetupStore(self.data)
        path = self.data / "local-node" / "agent-config.json"
        legacy = dict(CUSTOM, id="goose")
        other = dict(legacy, args=["--node-secret"])
        write_private(store.legacy_path, json.dumps(dict(custom_acp=[legacy])).encode())
        write_private(path, json.dumps(dict(adapter_paths={}, custom_acp=[other])).encode())

        def api(root, body=None, status=200):
            suffix = "/custom-acp" if body else ("/state" if root == setup else "/setup")
            code, _, raw = request(srv.server_port, "POST" if body else "GET", root + suffix, body)
            self.assertEqual(code, status, raw)
            self.assertNotIn(b"node-secret", raw)
            self.assertNotIn(b"fixture", raw)
            return json.loads(raw)

        with patch.object(NodeApp, "_discover_adapters"), patch.object(NodeApp, "_schedule_probes"), \
                patch("hyperade_node_agent.discovery._locate", return_value=(False, "not_in_path")), \
                patch("hyperade_hub_gateway.onboarding.running_wsl_distros", return_value=[]), \
                running(GatewayServer(("127.0.0.1", 0), Gateway(data_dir=self.data), token=TOKEN)) as srv:
            displayed = {r["source"]: r["id"] for r in api(setup)["custom_acp"]}
            self.assertEqual(displayed, {"node": "goose#node", "setup": "goose#setup"})
            self.assertEqual({r["source"]: r["id"] for r in api(node)["custom_acp"]}, displayed)
            for root in (setup, node):
                api(root, dict(CUSTOM, action="add", id=displayed["setup"]), 400)
                api(root, dict(action="remove", id="extra#node"), 400)
                api(root, dict(action="remove", id="goose#setup", source="node"), 400)
                self.assertEqual(api(root, dict(action="remove", id="goose"), 409)["error"], "ambiguous_acp_conflict")
            result = api(setup, dict(action="remove", id=displayed["node"]))
            self.assertEqual([(r["id"], r["source"]) for r in result["custom_acp"]], [("goose", "setup")])
            self.assertNotIn("custom_acp_conflicts", json.loads(path.read_bytes()))
            store.load()
            self.assertEqual(store.custom_acp_conflicts, [legacy])
            api(node, dict(action="remove", id=displayed["node"]), 409)
            self.assertEqual(api(node, dict(action="remove", id=displayed["setup"]))["custom_acp_conflicts"], [])
            self.assertEqual(api(setup)["custom_acp"], [])
            store.load()
            self.assertFalse(store.custom_acp_conflicts)

    def test_renamed_acp_edits_only_the_target_in_each_private_config(self):
        store = SetupStore(self.data)
        path = self.data / "local-node" / "agent-config.json"
        legacy = dict(CUSTOM, id="goose")
        renamed = dict(legacy, id="my-goose")
        node_only = dict(CUSTOM, id="node-extra")
        different = dict(CUSTOM, id="shared", command="setup-cli")
        setup_rows = [CUSTOM, different]
        node_rows = [node_only, dict(different, command="node-cli")]
        write_private(store.legacy_path, json.dumps(dict(custom_acp=[*setup_rows, legacy])).encode())
        write_private(path, json.dumps(dict(adapter_paths={}, custom_acp=node_rows)).encode())
        with patch.object(NodeApp, "_discover_adapters"), patch.object(NodeApp, "_schedule_probes"), \
                patch("hyperade_node_agent.discovery._locate", return_value=(False, "not_in_path")), \
                closing(Gateway(data_dir=self.data)) as hub:
            original = path.read_bytes()
            for request_body in (dict(CUSTOM, action="add", args=["--different"]),
                                 dict(action="remove", id="shared")):
                with self.assertRaises(AdapterError) as conflict:
                    hub.setup_custom_acp(request_body)
                self.assertEqual(conflict.exception.status, 409)
            self.assertEqual(path.read_bytes(), original)
            self.assertFalse(store.path.exists())
            with patch("hyperade_hub_gateway.setup.write_private", side_effect=OSError), self.assertRaises(AdapterError):
                hub.setup_custom_acp(dict(renamed, action="add"))
            self.assertEqual(hub.local.app._custom_acp, node_rows)
            self.assertEqual(json.loads(path.read_bytes())["custom_acp"], node_rows)
            hub.setup_custom_acp(dict(renamed, action="add"))
            self.assertEqual(store.load()["custom_acp"], [*setup_rows, renamed])
            self.assertEqual(store.custom_acp_conflicts, [legacy])
            self.assertEqual(json.loads(path.read_bytes())["custom_acp"], [*node_rows, renamed])
            hub.local.app.update_custom_acp(dict(action="remove", id="my-goose"))
            self.assertEqual(store.load()["custom_acp"], setup_rows)
            self.assertEqual(json.loads(path.read_bytes())["custom_acp"], node_rows)
            self.assertEqual(store.custom_acp_conflicts, [legacy])

    def test_setup_conflict_fallback_without_embedded_node_never_exposes_args(self):
        write_private(SetupStore(self.data).legacy_path, json.dumps(dict(custom_acp=[dict(CUSTOM, id="goose")])).encode())
        conflicts = self.hub(app=False)._setup_snapshot()["custom_acp_conflicts"]
        self.assertEqual(conflicts, [dict(id="goose", display_name="Extra", command="extra-cli", source="setup")])

    @unittest.skipIf(os.name == "nt", "POSIX directory modes")
    def test_existing_0755_data_directory_is_not_tightened(self):
        self.data.chmod(0o755)
        store = SetupStore(self.data)
        self.assertEqual(store.load(), validate_setup({}))
        self.assertTrue(store.save({"mobile_tailscale": {"enabled": True}})["mobile_tailscale"]["enabled"])
        self.assertTrue(store.load()["mobile_tailscale"]["enabled"])
        self.assertEqual(self.data.stat().st_mode & 0o777, 0o755)
        self.assertEqual(store.path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(store.path.stat().st_mode & 0o777, 0o600)
        store.path.parent.chmod(0o755)
        with self.assertRaises(PermissionError):
            store.load()
        with self.assertRaises(PermissionError):
            store.save({})

    def test_setup_routes_auth_real_mode_redaction_and_extension_reload(self):
        hub = self.hub()
        plug = self.data / "sample"
        with private_directory(plug, create=True):
            write_private(plug / "extension.json", json.dumps({
                "schema": 1, "id": "sample", "name": "Sample", "version": "1.0.0", "target": "both",
            }).encode("utf-8"))
        with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as srv:
            port = srv.server_port
            self.assertEqual(request(port, "GET", "/api/setup/state", auth=False)[0], 401)
            self.assertEqual(request(port, "POST", "/api/setup/ext-dirs", {"action": "add", "path": "."})[0], 400)
            with directory_link(self.data / "shortcut", plug):
                self.assertEqual(request(port, "POST", "/api/setup/ext-dirs",
                                         {"action": "add", "path": str(self.data / "shortcut")})[0], 400)
            with patch("hyperade_hub_gateway.extensions._trusted_acl", return_value=False):
                self.assertEqual(request(port, "POST", "/api/setup/ext-dirs", {"action": "add", "path": str(plug)})[0], 400)
            status, _, raw = request(port, "POST", "/api/setup/ext-dirs", {"action": "add", "path": str(plug)})
            self.assertEqual(status, 200, raw)
            rows = json.loads(raw)["extensions"]
            self.assertEqual([rows[role][0]["status"] for role in ("hub", "node")], ["active", "active"])
            previous = hub.local.app.extensions
            status, _, raw = request(port, "POST", "/api/setup/custom-acp", {"action": "add", **CUSTOM})
            self.assertEqual(status, 200, raw)
            self.assertNotIn(b"fixture", raw)
            self.assertIn("mesh", json.loads(raw))
            self.assertEqual(SetupStore(self.data).load()["custom_acp"], [CUSTOM])
            status, _, raw = request(port, "POST", "/api/setup/rescan", {})
            self.assertEqual((status, set(json.loads(raw))), (200, {"diagnostics", "mesh"}))
            self.assertEqual(request(port, "POST", "/api/setup/custom-acp", {"action": "remove", "id": "extra"})[0], 200)
            self.assertEqual(request(port, "POST", "/api/setup/ext-dirs", {"action": "remove", "path": str(plug)})[0], 200)
            self.assertTrue(previous.closed.is_set())
            self.assertTrue(plug.is_dir())
            self.assertFalse(hub.extensions.listing())
            self.assertFalse(hub.config.exists())
            hub.toggle_demo(True)
            for method, path in (
                ("GET", "/api/setup/state"), ("POST", "/api/setup/rescan"),
                ("POST", "/api/setup/custom-acp"),
                ("GET", "/api/mesh/host-node"), ("POST", "/api/onboarding/mobile-access"),
            ):
                self.assertEqual(request(port, method, path, {} if method == "POST" else None)[0], 409)

    def firewall_hub(self):
        # An unpaired hub needs no stored mesh identity. Keep real loopback auth.
        with patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError):
            return self.hub(app=False)

    def test_firewall_only_for_live_loopback_owner(self):
        hub = self.firewall_hub()
        path = "/api/setup/firewall"
        result = {"supported": True, "status": "missing", "detail": "fixture", "hint": "fixture"}
        with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as srv, \
                patch("hyperade_hub_gateway.onboarding.probe_firewall", return_value=result) as probe:
            port = srv.server_port
            self.assertEqual(request(port, "GET", path, auth=False)[0], 401)
            self.assertEqual(request(port, "HEAD", path)[0], 405)
            self.assertEqual(request(port, "POST", path)[0], 405)
            self.assertEqual(request(port, "GET", path + "?port=80")[0], 400)
            self.assertEqual(request(port, "GET", path, headers={"X-Forwarded-For": IP})[0], 403)
            for auth in (False, True):
                self.assertEqual(request(port, "GET", path, headers={"Authorization": "Bearer fixture"}, auth=auth)[0], 403)
            with patch.object(Handler, "_ingress", return_value=ip_address(IP)):
                self.assertEqual(request(port, "GET", path)[0], 403)
            with running(srv.tunnel_listener(0, "hub.example.test", Mock())) as tunnel:
                self.assertEqual(request(tunnel.server_port, "GET", path, headers={"Host": "hub.example.test"})[0], 403)
            probe.assert_not_called()
            status, _, raw = request(port, "GET", path)
            self.assertEqual((status, json.loads(raw)), (200, result))
            probe.assert_called_once_with((port, 18090))
            cookie = "hyperade_session=" + srv.browser.claim(srv.browser.issue())
            self.assertEqual(request(port, "GET", path, auth=False, headers={"Cookie": cookie})[0], 200)
            probe.reset_mock()
            hub.toggle_demo(True)
            self.assertEqual(request(port, "GET", path)[0], 403)
            probe.assert_not_called()

    def test_firewall_releases_setup_lock_and_discards_result_on_mode_change(self):
        hub = self.firewall_hub()
        entered, release = Event(), Event()

        def slow_probe(ports):
            entered.set()
            release.wait(3)
            return {"detail": "stale"}

        with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as srv, ThreadPoolExecutor(1) as pool, \
                patch("hyperade_hub_gateway.onboarding.probe_firewall", slow_probe):
            pending = pool.submit(request, srv.server_port, "GET", "/api/setup/firewall")
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(hub._setup_lock.acquire(timeout=0.5))
                hub._setup_lock.release()
                hub.toggle_demo(True)
            finally:
                release.set()
            status, _, raw = pending.result(timeout=2)
            self.assertEqual(status, 403)
            self.assertNotIn(b"stale", raw)

    def test_host_ipv4_code_expiry_disable_and_gateway_close(self):
        hub = self.hub()
        app = hub.local.app
        with self.assertRaises(ValueError):
            NodeServer(app, "0.0.0.0", 18090, owns_app=False)
        with self.assertRaises(ValueError):
            NodeServer(app, "fd7a:115c:a1e0::1", 18090, owns_app=False)
        with patch("hyperade_node_agent.NodeServer") as node, patch("hyperade_hub_gateway.onboarding.start_listener",
                                                                    side_effect=lambda server: server):
            node.return_value.server_address = IP, 18090
            node.return_value.app = app
            with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as srv:
                route = "/api/mesh/host-node"
                status, _, raw = request(srv.server_port, "POST", route + "/enable", {})
                self.assertEqual(status, 200, raw)
                state = json.loads(raw)
                self.assertEqual((state["port"], state["expires_in"], state["running"]), (18090, 60, True))
                self.assertRegex(state["code"], r"^[0-9]{6}$")
                self.assertRegex(state["fingerprint"], r"^[a-f0-9]{64}$")
                self.assertNotEqual(state["node_id"], hub.local_id)
                node.assert_called_once_with(app, IP, 18090, owns_app=False)
                status, _, raw = request(srv.server_port, "POST", route + "/code", {})
                self.assertEqual(status, 200, raw)
                code = json.loads(raw)["code"]
                self.assertNotEqual(state["code"], code)
                # A second default Hub identifies locally as "local". That must not collide with the host's mesh ID.
                peer = dict(hub._self("100.64.2.11"), name="Controller")
                paired = app.redeem_pairing_code(code, peer)
                self.assertTrue(paired["paired"])
                self.assertEqual(paired["local"]["id"], state["node_id"])
                client = ClientHandshake(peer["id"], state["node_id"], hub.seed,
                                         parse_public_key(state["public_key"]), SessionStore())
                hello = app.accept_handshake(vars(client.hello))
                self.assertIsNotNone(client.finish(ServerHello(**hello)))
                self.assertIsNone(app.active_pairing_code())
                self.assertEqual(request(srv.server_port, "POST", route + "/disable", {})[0], 200)
                node.return_value.shutdown.assert_called_once()
                node.return_value.server_close.assert_called_once()
                self.assertFalse(SetupStore(self.data).load()["host_node"]["enabled"])
                self.assertFalse(app._closed.is_set())
                self.assertEqual(request(srv.server_port, "POST", route + "/enable", {})[0], 200)
                self.assertTrue(SetupStore(self.data).load()["host_node"]["enabled"])
                hub.close()
                self.assertEqual(node.return_value.server_close.call_count, 2)
                self.assertTrue(app._closed.is_set())

    def test_mobile_secondary_policy_sharing_and_qr_lifecycle(self):
        hub = self.hub(app=False)
        with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as srv:
            port = srv.server_port
            initial = hub.onboarding_qr()
            self.assertFalse(initial["reachable_from_phone"])
            path = "/api/onboarding/mobile-access"
            fake = Mock(server_address=(IP, port))
            with patch.object(srv, "mobile_listener", return_value=fake) as launch,                     patch("hyperade_hub_gateway.onboarding.start_listener", side_effect=lambda server: server):
                status, _, raw = request(port, "POST", path, {"enabled": True})
                self.assertEqual(status, 200, raw)
                qr = json.loads(raw)
                self.assertTrue(qr["reachable_from_phone"])
                self.assertTrue(qr["mobile_tailscale_enabled"])
                self.assertEqual(qr["bound_host"], IP)
                self.assertEqual(qr["url"], f"http://{IP}:{port}/")
                self.assertFalse(qr["warnings"])
                launch.assert_called_once_with(IP)
                self.assertTrue(SetupStore(self.data).load()["mobile_tailscale"]["enabled"])
                status, _, raw = request(port, "POST", path, {"enabled": False})
                self.assertEqual(status, 200, raw)
                self.assertFalse(json.loads(raw)["reachable_from_phone"])
                self.assertFalse(SetupStore(self.data).load()["mobile_tailscale"]["enabled"])
                fake.shutdown.assert_called_once()
                fake.server_close.assert_called_once()
                self.assertFalse(hub.closed.is_set())
                self.assertEqual(request(port, "GET", "/api/health")[0], 200)

            def no_bind(secondary, address, handler, *, borrowed):
                self.assertTrue(borrowed)
                secondary.borrowed, secondary.server_address, secondary.server_port = True, address, address[1]
                secondary.listener_closed = Event()

            with patch.object(BorrowedListener, "__init__", no_bind):
                secondary = srv.mobile_listener(IP)
            self.assertIs(secondary.browser, srv.browser)
            self.assertIs(secondary.gateway, hub)
            self.assertIs(secondary.token, srv.token)
            self.assertFalse(secondary.verify_request(None, ("127.0.0.1", 1)))
            self.assertFalse(secondary.verify_request(None, ("192.168.1.2", 1)))
            self.assertTrue(secondary.verify_request(None, ("100.64.2.11", 1)))
            handler = Handler.__new__(Handler)
            handler.server, handler.connection = secondary, Mock()
            handler.connection.getsockname.return_value = IP, port
            handler.client_address = "100.64.2.11", 1
            for host, accepted in ((IP, True), (f"{IP}:{port}", True), ("localhost", False),
                                   (f"{IP}:9", False), ("bad.example", False)):
                handler.headers = Message()
                handler.headers["Host"] = host
                self.assertEqual(handler._ingress(hub) is not None, accepted)
            handler.headers.replace_header("Host", IP)
            handler.headers["Origin"] = "https://other.example"
            self.assertIsNone(handler._ingress(hub))
            with patch.object(BorrowedListener, "server_close") as close:
                secondary.server_close()
                close.assert_called_once()
            self.assertFalse(hub.closed.is_set())

    def test_restore_both_listeners_with_no_pairing_code_on_startup(self):
        SetupStore(self.data).save({"host_node": {"enabled": True, "port": 19090},
                                    "mobile_tailscale": {"enabled": True}})
        with patch("hyperade_node_agent.NodeServer") as constructor, \
                patch("hyperade_hub_gateway.onboarding.start_listener", side_effect=lambda server: server):
            host = constructor.return_value
            host.server_address = IP, 19090
            hub = self.hub()
            host.app = hub.local.app
            constructor.assert_called_once_with(host.app, IP, 19090, owns_app=False)
            self.assertNotIn("active_code", hub.host_node_state())
            mobile = Mock()
            with patch.object(GatewayServer, "mobile_listener", return_value=mobile):
                with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as primary:
                    mobile.server_address = IP, primary.server_port
                    self.assertTrue(hub.onboarding_qr()["reachable_from_phone"])
            mobile.shutdown.assert_called_once()
            mobile.server_close.assert_called_once()
            host.shutdown.assert_called_once()
            self.assertTrue(SetupStore(self.data).load()["mobile_tailscale"]["enabled"])

    def test_host_bind_diagnostic_uses_actual_error_without_probing_or_issuing_code(self):
        hub = self.hub()
        for number, winerror, expected in (
            (errno.EADDRINUSE, None, "host_port_in_use"),
            (errno.EADDRNOTAVAIL, None, "host_address_unavailable"),
            (errno.EACCES, None, "host_port_restricted"),
            (errno.EPERM, None, "host_port_restricted"),
            (errno.EINVAL, 10048, "host_port_in_use"),
            (errno.EINVAL, 10049, "host_address_unavailable"),
            (errno.EACCES, 10013, "host_port_restricted"),
            (errno.EINVAL, None, "host_node_bind_failed"),
            (None, None, "host_node_bind_failed"),
        ):
            exc = OSError(number, "private placeholder") if number else RuntimeError("private placeholder")
            if winerror:
                exc.winerror = winerror
            with self.subTest(number=number, winerror=winerror), \
                    patch("hyperade_node_agent.NodeServer", side_effect=exc) as bind, \
                    patch.object(hub, "_save_setup") as save, \
                    patch.object(hub.local.app, "issue_pairing_code") as issue:
                with self.assertRaises(AdapterError) as error:
                    hub.host_node_action("enable", {"port": 19090})
                self.assertEqual(error.exception.code, expected)
                for _ in range(2):
                    state = hub.host_node_state()
                    self.assertEqual((state["error_code"], state["error_port"]), (expected, 19090))
                    self.assertEqual(state["error"], error.exception.message)
                    self.assertNotIn("private placeholder", state["error"])
                    self.assertFalse(state["enabled"] or state["running"])
                    self.assertNotIn("active_code", state)
                bind.assert_called_once_with(hub.local.app, IP, 19090, owns_app=False)
                save.assert_not_called()
                issue.assert_not_called()

    def test_host_retry_preserves_configured_port_and_get_does_not_rotate_code(self):
        SetupStore(self.data).save({"host_node": {"enabled": True, "port": 19090}})
        with patch("hyperade_node_agent.NodeServer", side_effect=OSError(errno.EADDRINUSE, "busy")) as bind:
            hub = self.hub()
            self.assertEqual(hub.host_node_state()["error_code"], "host_port_in_use")
            self.assertEqual(hub._mutual_host(IP), (None, False))
            self.assertEqual(hub.host_node_state()["error_port"], 19090)
            self.assertEqual(bind.call_count, 2)
        with patch("hyperade_node_agent.NodeServer") as node, \
                patch("hyperade_hub_gateway.onboarding.start_listener", side_effect=lambda server: server):
            node.return_value.server_address = IP, 19090
            node.return_value.app = hub.local.app
            for bad in ([], None, {"port": 1}, {"port": True}, {"extra": 1}):
                with self.assertRaises(ValueError):
                    hub.host_node_action("enable", bad)
            first = hub.host_node_action("enable", {})
            for _ in range(2):
                state = hub.host_node_state()
                self.assertTrue(state["running"] and state["enabled"])
                self.assertEqual(state["active_code"]["challenge_id"], first["active_code"]["challenge_id"])
                self.assertFalse({"error", "error_code", "error_port"} & state.keys())
            node.assert_called_once_with(hub.local.app, IP, 19090, owns_app=False)
            hub.host_node_action("disable", {})
            self.assertNotIn("active_code", hub.host_node_state())

    def test_host_offline_is_not_a_port_conflict(self):
        hub = self.hub()
        hub.discover.return_value = {"self": {"online": False, "tailscale_ip": IP}, "peers": []}
        with patch("hyperade_node_agent.NodeServer") as bind:
            with self.assertRaises(AdapterError) as error:
                hub.host_node_action("enable", {})
            self.assertEqual(error.exception.code, "tailscale_unavailable")
            self.assertFalse(hub.host_node_state()["tailscale_available"])
            self.assertEqual(hub.host_node_state()["error_code"], "tailscale_unavailable")
            bind.assert_not_called()

    def test_restore_fail_soft_when_offline_or_port_busy(self):
        SetupStore(self.data).save({"host_node": {"enabled": True}, "mobile_tailscale": {"enabled": True}})
        with patch("hyperade_node_agent.NodeServer", side_effect=OSError):
            hub = self.hub()
        host = hub.host_node_state()
        self.assertEqual((host["enabled"], host["running"]), (True, False))
        self.assertIn("端口", host["error"])
        hub.discover.return_value = {"self": {"tailscale_ip": "0.0.0.0"}, "peers": []}
        with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as srv:
            qr = hub.onboarding_qr()
            self.assertFalse(qr["reachable_from_phone"])
            self.assertFalse(qr["tailscale_available"])
            self.assertIn("Tailscale IPv4", qr["error"])
            self.assertEqual(request(srv.server_port, "POST", "/api/mesh/host-node/enable", {})[0], 503)
            self.assertEqual(request(srv.server_port, "GET", "/api/health")[0], 200)
