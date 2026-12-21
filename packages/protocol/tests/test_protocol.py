"""Run on host: python -B -X utf8 -m unittest discover -s packages/protocol/tests -v."""

import json
import re
import socket
import sys
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import get_args

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE))

import hyperade_protocol as p
from hyperade_protocol import validation
from hyperade_protocol.acp import partition_stored_acp, validate_custom_acp
from hyperade_protocol.listeners import BorrowedListener


THREAD_OPTIONAL_EVENTS = (
    "heartbeat", "mesh.updated", "mesh.peer_paired", "system.update_available", "system.update_progress",
    "drop.clip_added", "drop.outbox_updated", "extensions.updated", "approval.external", "inbox.updated",
    "room.updated", "room.paused", "automation.run_finished",
)


def schema(name):
    return p.decode_json((PACKAGE / "schemas" / f"{name}.schema.json").read_bytes())


def registry():
    return {
        "schema": 1,
        "hub": {"ingress_mode": "tailscale-direct"},
        "nodes": [{
            "id": "node-a", "name": "Workstation", "tailscale_ip": "100.64.0.2", "port": 18089,
            "public_key": "ed25519:" + "A" * 43 + "=", "adapters": ["codex"], "drop_enabled": True,
        }],
    }


def event():
    return {
        "seq": 0, "ts": "2028-02-29T12:00:00.123456789Z", "node_id": "node-a",
        "adapter_id": "codex", "type": "turn.delta", "thread_id": "thread-1", "payload": {"text": "hi"},
    }


class ListenerTests(unittest.TestCase):
    def test_primary_listener_rejects_duplicate_bind_and_releases_port(self):
        class Listener(BorrowedListener, ThreadingHTTPServer):
            pass

        with Listener(("127.0.0.1", 0), BaseHTTPRequestHandler, borrowed=False) as primary:
            address = primary.server_address
            with self.assertRaises(OSError), Listener(address, BaseHTTPRequestHandler, borrowed=False):
                pass
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.assertFalse(primary.allow_reuse_address)
                self.assertEqual(primary.socket.getsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE), 1)
            else:
                self.assertEqual(primary.allow_reuse_address, ThreadingHTTPServer.allow_reuse_address)

        with Listener(address, BaseHTTPRequestHandler, borrowed=False) as reopened:
            self.assertEqual(reopened.server_address, address)


class SchemaTests(unittest.TestCase):
    def test_valid_json_dialect_and_local_references(self):
        def walk(value, definitions):
            if isinstance(value, dict):
                if "$ref" in value:
                    self.assertTrue(value["$ref"].startswith("#/$defs/"))
                    self.assertIn(value["$ref"].rsplit("/", 1)[1], definitions)
                for child in value.values():
                    walk(child, definitions)
            elif isinstance(value, list):
                for child in value:
                    walk(child, definitions)

        names = ("nodes", "events", "drop", "mesh", "handoff", "room")
        self.assertEqual({f"{name}.schema.json" for name in names},
                         {path.name for path in (PACKAGE / "schemas").glob("*.json")})
        for name in names:
            with self.subTest(schema=name):
                document = schema(name)
                self.assertEqual(document["$schema"], "https://json-schema.org/draft/2020-12/schema")
                walk(document, document.get("$defs", {}))

    def test_room_schema_and_wire_records(self):
        document = schema("room")
        room = dict(id="r", title="Plan", mode="divide", status="active", lead_seat_id="s", phase="idle",
                    epoch=1, unassisted_turns=0, max_turns=60, created_at=1, updated_at=1.5, deleted_at=None)
        seat = dict(id="s", room_id="r", nickname="atlas-2", node_id="node-a", adapter_id="codex",
                    workspace_id="ws", worktree_branch=None, worktree_task_id=None, thread_id=None,
                    permission_tier="ask", status="idle", is_starter=True, epoch=1, last_activity_at=None)
        task = dict(id="t", room_id="r", title="Check", description="", kind="review", status="doing",
                    owner_seat_id="s", needs=["prev"], result_summary=None, epoch=2, updated_at=2)
        message = dict(id=1, room_id="r", root_id="root", from_seat_id=None, to_seat_id="s",
                       reply_to_msg_id=None, room_epoch=1, kind="user", head_line="界😀", body="界😀\r\nx",
                       char_len=5, created_at=2)
        cases = (
            ("room", validation.validate_room, room, (
                {"title": " "}, {"title": "a\nb"}, {"title": "x" * 201}, {"mode": "other"}, {"phase": "done"},
                {"epoch": True}, {"max_turns": 201}, {"unassisted_turns": -1}, {"status": "deleted"},
                {"updated_at": float("inf")},
            )),
            ("roomSeat", validation.validate_room_seat, seat, (
                {"execution_policy": "plan"}, {"policy_enforcement": None},
                {"nickname": "Atlas"}, {"nickname": "a_b"}, {"permission_tier": "admin"}, {"is_starter": 1},
                {"node_id": "bad/id"}, {"last_activity_at": False}, {"thread_id": []}, {"epoch": 0},
            )),
            ("roomTask", validation.validate_room_task, task, (
                {"kind": "unknown"}, {"needs": "[]"}, {"needs": ["x", "x"]}, {"needs": ["t"]},
                {"needs": [None]}, {"result_summary": []}, {"status": "idle"},
            )),
            ("roomMessage", validation.validate_room_message, message, (
                {"id": True}, {"kind": "work"}, {"room_epoch": 0}, {"reply_to_msg_id": 0}, {"char_len": 6},
                {"head_line": "界😀\r"}, {"body": "\ud800"}, {"from_seat_id": 1},
            )),
        )
        self.assertEqual(document["oneOf"], [{"$ref": f"#/$defs/{name}"} for name, *_ in cases])
        for name, validate, value, changes in cases:
            shape = document["$defs"][name]
            with self.subTest(record=name):
                self.assertFalse(shape["additionalProperties"])
                self.assertEqual(set(shape["required"]), set(value))
                optional = {"execution_policy", "policy_enforcement"} if name == "roomSeat" else set()
                self.assertEqual(set(shape["properties"]), set(value) | optional)
                self.assertIs(validate(value), value)
                self.assertEqual(validate(p.decode_json(p.encode_json(value))), value)
                with self.assertRaises(ValueError):
                    validate({k: v for k, v in value.items() if k != "id"})
                for field, spec in shape["properties"].items():
                    for option in spec.get("enum", ()):
                        record = dict(value, **{field: option})
                        if name == "room" and option == "deleted":
                            record["deleted_at"] = 3
                        self.assertIs(validate(record), record)
            for patch in (*changes, {"extra": True}):
                with self.subTest(record=name, patch=patch), self.assertRaises(ValueError):
                    validate(value | patch)

    def test_registry_and_events_contract(self):
        nodes = schema("nodes")
        hub, node = nodes["$defs"]["hub"], nodes["$defs"]["node"]
        events = schema("events")
        for definition, model in ((nodes, p.NodesRegistry), (hub, p.HubConfig), (node, p.NodeConfig)):
            self.assertEqual(set(definition["required"]), set(model.__required_keys__))
            self.assertEqual(set(definition["properties"]) - set(definition["required"]),
                             set(model.__optional_keys__))
        self.assertEqual(hub["properties"]["listen"]["default"], p.DEFAULT_LISTEN)
        self.assertEqual(tuple(hub["properties"]["allowed_cidrs"]["default"]), p.DEFAULT_ALLOWED_CIDRS)
        self.assertEqual(node["properties"]["icon"]["default"], p.DEFAULT_ICON)
        self.assertEqual(node["properties"]["kind"]["default"], "host")
        for name in ("kind", "transport"):
            self.assertEqual(tuple(node["properties"][name]["enum"]), get_args(p.NodeConfig.__annotations__[name]))
        caps = node["properties"]["capabilities"]
        self.assertFalse(caps["additionalProperties"])
        self.assertEqual(set(caps["properties"]), p.NodeCapabilities.__optional_keys__)
        self.assertFalse(p.NodeCapabilities.__required_keys__)
        self.assertTrue(all(shape == {"type": "boolean"} for shape in caps["properties"].values()))
        self.assertEqual(p.ADAPTER_IDS, ("codex", "agy-acp", "claude-code", "opencode", "gemini-cli",
                                         "kimi-code", "qwen-code", "pi-rpc", "dsh",
                                         "goose", "auggie", "cline", "copilot", "claude-acp"))
        self.assertEqual(get_args(p.BuiltinAdapterId), p.ADAPTER_IDS)
        self.assertIs(p.AdapterId, str)
        self.assertEqual(tuple(events["properties"]["type"]["enum"]), p.EVENT_TYPES)
        self.assertEqual(tuple(events["if"]["properties"]["type"]["enum"]), THREAD_OPTIONAL_EVENTS)
        for shape in (node["properties"]["adapters"]["items"], events["properties"]["adapter_id"]):
            self.assertEqual(shape, {"type": "string", "pattern": "^[a-z0-9][a-z0-9_-]{0,31}$"})
        self.assertEqual(events["else"]["required"], ["thread_id"])

    def test_drop_and_mesh_contract(self):
        drop = schema("drop")["$defs"]
        mesh = schema("mesh")["$defs"]
        for definition, model in (
            (drop["initRequest"], p.DropInitRequest), (drop["initResponse"], p.DropInitResponse),
            (drop["sessionRequest"], p.DropFinishRequest), (drop["finishResponse"], p.DropReceipt),
            (drop["cancelResponse"], p.DropCancelResponse), (mesh["peer"], p.MeshPeer),
            (mesh["stateResponse"], p.MeshStateResponse), (mesh["discoverResponse"], p.MeshDiscoverResponse),
            (mesh["pairRequest"], p.PairRequest), (mesh["pairResponse"], p.PairResponse),
            (mesh["pairLocal"], p.PairResponse.__annotations__["local"]),
            (mesh["handshakeRequest"], p.HandshakeRequest), (mesh["handshakeResponse"], p.HandshakeResponse),
        ):
            with self.subTest(model=model.__name__):
                required = set(definition["required"])
                self.assertEqual(required, set(model.__required_keys__))
                self.assertEqual(set(definition["properties"]) - required, set(model.__optional_keys__))
                self.assertFalse(definition["additionalProperties"])
        self.assertEqual(drop["finishRequest"], drop["cancelRequest"])
        size = {"type": "integer", "minimum": 1, "maximum": 107_374_182_400}
        for name in ("initRequest", "initResponse", "finishResponse"):
            self.assertEqual(drop[name]["properties"]["size"], size)
        self.assertEqual(p.MAX_FILE, size["maximum"])
        self.assertEqual(drop["initResponse"]["properties"]["chunk_size"]["maximum"], p.MAX_CHUNK)
        self.assertLessEqual(p.CHUNK_SIZE, p.MAX_CHUNK)
        unix_seconds = {"type": "number", "exclusiveMinimum": 0}
        self.assertEqual(drop["finishResponse"]["properties"]["saved_at"], unix_seconds)
        self.assertEqual(set(mesh["peer"]["required"]), {"id", "name", "tailscale_ip", "port", "public_key"})
        self.assertEqual(set(mesh["pairLocal"]["required"]), {"id", "name", "public_key"})
        self.assertEqual(mesh["pairResponse"]["required"], ["paired"])
        self.assertEqual(mesh["pairResponse"]["properties"], {
            "paired": {"type": "boolean"}, "local": {"$ref": "#/$defs/pairLocal"},
            "peer": {"$ref": "#/$defs/peer"}, "error": {"type": "string"},
            "transport": {"type": "string", "enum": ["loopback", "lan", "tailscale"]},
            "mutual": {"type": "boolean"}, "reverse_peer": {"$ref": "#/$defs/peer"},
        })
        self.assertEqual(get_args(p.PairResponse.__annotations__["transport"]),
                         tuple(mesh["pairResponse"]["properties"]["transport"]["enum"]))
        client = mesh["handshakeRequest"]["properties"]
        server = mesh["handshakeResponse"]["properties"]
        self.assertEqual(set(client), {"initiator", "responder", "timestamp", "nonce", "ephemeral", "signature"})
        self.assertEqual(set(server), {"ephemeral", "ttl_seconds", "signature"})
        node_id = schema("nodes")["$defs"]["node"]["properties"]["id"]
        for field in ("initiator", "responder"):
            self.assertEqual(client[field], node_id)
        self.assertEqual(mesh["peer"]["properties"]["id"], node_id)
        self.assertEqual(mesh["pairLocal"]["properties"]["id"], node_id)
        self.assertEqual(client["timestamp"], {"type": "string", "pattern": "^[0-9]+$"})
        self.assertEqual(server["ttl_seconds"], {"type": "integer", "minimum": 1})
        for field, length in (("nonce", 32), ("ephemeral", 64), ("signature", 128)):
            with self.subTest(handshake_field=field):
                self.assertEqual(client[field], {"type": "string", "pattern": f"^[0-9a-f]{{{length}}}$"})
                if field != "nonce":
                    self.assertEqual(server[field], client[field])
        self.assertEqual(p.HandshakeRequest.__annotations__["timestamp"], str)
        self.assertEqual(p.HandshakeResponse.__annotations__["ttl_seconds"], int)
        code = mesh["pairRequest"]["properties"]["code"]["pattern"]
        self.assertIsNotNone(re.fullmatch(code, "001234"))
        for invalid in ("12345", "1234567", "1234ab", "123456\n"):
            self.assertIsNone(re.fullmatch(code, invalid))

    def test_policy_and_worktree_fixtures(self):
        fixtures = PACKAGE / "fixtures"
        spec = p.decode_json((fixtures / "execution_policy.json").read_bytes())
        self.assertEqual(tuple(spec["policies"]), p.EXECUTION_POLICIES)
        self.assertEqual(tuple(spec["enforcement_levels"]), p.POLICY_ENFORCEMENTS)
        self.assertEqual(spec["error_codes"], p.POLICY_ERRORS)
        props = schema("room")["$defs"]["roomSeat"]["properties"]
        self.assertEqual(props["execution_policy"]["enum"], spec["policies"])
        self.assertEqual(props["policy_enforcement"]["enum"], spec["enforcement_levels"])
        adapters = spec["adapters"]
        for adapter in adapters.values():
            self.assertEqual(set(adapter["policy_support"]), set(p.EXECUTION_POLICIES))
            for policy, level in adapter["policy_support"].items():
                self.assertEqual(p.validate_execution_policy(policy), policy)
                self.assertEqual(p.validate_policy_enforcement(level), level)
        for aid in ("claude-acp", "agy-acp"):
            self.assertIs(adapters[aid]["rpc"]["read_only"]["gateway_deny_writes"], True)
        self.assertEqual(adapters["agy-acp"]["skip_permissions"]["read_only"], "prompt_only")
        self.assertEqual(adapters["experimental_acp"]["policy_support"]["full_access"], "unsupported")
        runtime = p.decode_json((fixtures / "worktree_runtime.json").read_bytes())
        self.assertEqual(runtime["slot_range"], dict(min=p.WORKTREE_SLOT_MIN, max=p.WORKTREE_SLOT_MAX))
        self.assertEqual(runtime["port_formula"], dict(base=p.WORKTREE_PORT_BASE, stride=p.WORKTREE_PORT_STRIDE))
        self.assertEqual(tuple(runtime["env_vars"]), p.WORKTREE_ENV_KEYS)
        for row in runtime["slot_vectors"]:
            self.assertEqual(p.worktree_port_base(row["slot_id"]), row["port_base"])
        for slot in (0, 65, True, 1.0):
            with self.assertRaises(ValueError):
                p.worktree_port_base(slot)

    def test_python_and_typescript_constants_agree(self):
        source = (PACKAGE / "ts" / "index.ts").read_text(encoding="utf-8")
        for name in (
            "HEADERS", "ROUTE_PREFIXES", "ADAPTER_IDS", "EVENT_TYPES", "EVENT_VERSION", "DEFAULT_LISTEN",
            "DEFAULT_ALLOWED_CIDRS", "DEFAULT_ICON", "CHUNK_SIZE", "MAX_CHUNK",
            "MAX_FILE", "HEARTBEAT_INTERVAL", "DEFAULT_MAX_JSON_BYTES", "MAX_TOOL_OUTPUT_BYTES", "MAX_BLOCKS_BYTES",
            "NODE_KINDS", "NODE_TRANSPORTS", "SLOT_NODE_KINDS",
            "EXECUTION_POLICIES", "POLICY_ENFORCEMENTS", "POLICY_ERRORS", "WORKTREE_ENV_KEYS",
            "WORKTREE_SLOT_MIN", "WORKTREE_SLOT_MAX", "WORKTREE_PORT_BASE", "WORKTREE_PORT_STRIDE",
        ):
            with self.subTest(constant=name):
                literal = re.search(rf"^export const {name} = (.*?)(?: as const)?;", source, re.M | re.S)
                self.assertIsNotNone(literal)
                expected = getattr(p, name)
                actual = int(literal[1]) if isinstance(expected, int) else json.loads(literal[1])
                self.assertEqual(actual, list(expected) if isinstance(expected, tuple) else expected)
        self.assertEqual(p.HEADERS["session_id"], "X-HyperADE-Session-Id")
        self.assertEqual(p.HEADERS["mac"], "X-HyperADE-MAC")
        self.assertEqual(get_args(p.NodeKind), p.NODE_KINDS)
        self.assertEqual(get_args(p.NodeTransport), p.NODE_TRANSPORTS)
        self.assertIn("ssh", p.NODE_TRANSPORTS)
        self.assertEqual(get_args(p.SlotNodeKind), p.SLOT_NODE_KINDS)


class CodecTests(unittest.TestCase):
    def test_unicode_scalar_values_in_nested_strings_and_keys(self):
        emoji = "\U0001f600"
        value = {emoji: [{"smile": emoji}]}
        for wire in (p.encode_json(value), br'{"\ud83d\ude00":[{"smile":"\ud83d\ude00"}]}'):
            self.assertEqual(p.decode_json(wire), value)
        for wire in (br'{"\ud800":1}', br'{"items":[{"text":"\udfff"}]}', r'["\ud800a"]'):
            with self.subTest(wire=wire), self.assertRaises(ValueError):
                p.decode_json(wire)

    def test_round_trip_and_byte_budget(self):
        value = {"word": "\u00e9", "nested": [1, 1.25, False, None]}
        encoded = p.encode_json(value)
        self.assertIsInstance(encoded, bytes)
        for wire in (encoded, encoded.decode("utf-8")):
            self.assertEqual(p.decode_json(wire, max_bytes=len(encoded)), value)
            with self.assertRaises(ValueError):
                p.decode_json(wire, max_bytes=len(encoded) - 1)
        with self.assertRaises(ValueError):
            p.decode_json(b" " * p.DEFAULT_MAX_JSON_BYTES + b"0")

    def test_rejects_non_finite_numbers_and_coerced_keys(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                p.encode_json({"nested": [value]})
        with self.assertRaises(ValueError):
            p.encode_json({"nested": [{1: "one", "1": "duplicate"}]})

    def test_rejects_bad_wire_json(self):
        for wire in (
            b'{"x":1,"x":2}', b'{"items":[{"a":1,"\\u0061":2}]}', "NaN", "Infinity",
            "-Infinity", "1e999", "-1e999", b'"\xff"', b"\xef\xbb\xbf{}", '{"x":}',
        ):
            with self.subTest(wire=wire), self.assertRaises(ValueError):
                p.decode_json(wire)


class ValidationTests(unittest.TestCase):
    def test_only_stored_v1_acp_collisions_can_be_quarantined(self):
        preset = dict(id="custom", display_name="Custom", command="custom-cli", args=["--mode", "acp"])
        for aid in p.ADAPTER_IDS:
            row = dict(preset, id=aid)
            with self.subTest(aid=aid), self.assertRaises(ValueError):
                validate_custom_acp([row])
            if aid in ("goose", "auggie", "cline", "copilot", "claude-acp"):
                self.assertEqual(partition_stored_acp([row, preset], []), ([preset], [row]))
            else:
                with self.assertRaises(ValueError):
                    partition_stored_acp([row], [])
        legacy = dict(preset, id="goose")
        for rows, conflicts in (([legacy, legacy], []), ([legacy], [legacy]), ([], [preset]),
                                ([dict(legacy, args=["--bad;arg"])], [])):
            with self.assertRaises(ValueError):
                partition_stored_acp(rows, conflicts)

    def test_node_id_boundaries(self):
        for value in ("0", "node-a", "a" * 32, "laptop_2"):
            self.assertEqual(p.validate_node_id(value), value)
        for value in ("", "-node", "A", "n.dot", "node-a\n", "a" * 33, "\u00e9", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                p.validate_node_id(value)

    def test_valid_registry_keeps_wire_shape(self):
        value = registry()
        self.assertEqual(p.validate_nodes_registry(value), value)
        self.assertNotIn("listen", value["hub"])
        value["hub"].update(
            listen="[::]:18089", ingress_mode="cloudflare-access",
            allowed_cidrs=["192.0.2.0/24", "2001:db8::/32"],
            cloudflare_access={"enabled": True, "issuer": "https://example.com",
                               "aud": "app", "owner_email": "a@example.com"},
        )
        value["nodes"][0].update(tailscale_ip="fd7a:115c:a1e0::1", port=65535, icon="chip")
        self.assertEqual(p.validate_nodes_registry(value), value)

    def test_rejects_malformed_registry(self):
        base = registry()
        for changes in (
            {"schema": True}, {"schema": 2}, {"schema": 1.0}, {"nodes": {}},
            {"nodes": base["nodes"] * 2}, {"unexpected": "field"},
            *({"hub": {"ingress_mode": "tailscale-direct", **hub}} for hub in (
                {"listen": 10}, {"ingress_mode": "public"}, {"allowed_cidrs": "127.0.0.0/8"},
                {"allowed_cidrs": ["100.64.0.0/33"]}, {"allowed_cidrs": ["192.0.2.1/24"]},
                {"allowed_cidrs": ["100.999.0.0/10"]}, {"cloudflare_access": {"enabled": False}},
            )),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                p.validate_nodes_registry({**base, **changes})

        for changes in (
            {"id": "Uppercase"}, {"port": 1023}, {"port": 65536}, {"port": 18089.0},
            {"public_key": "ed25519:short"}, {"drop_enabled": 1}, {"tailscale_ip": "999.1.1.1"},
            {"tailscale_ip": "fe80::1%eth0"}, {"adapters": ["../other"]}, {"adapters": "codex"},
            {"name": ""}, {"icon": None},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                p.validate_nodes_registry({**base, "nodes": [{**base["nodes"][0], **changes}]})

    def test_persistent_node_v2_options_are_incremental(self):
        value = registry()
        self.assertEqual(p.validate_nodes_registry(value), value)
        self.assertEqual(value["schema"], 1)
        self.assertTrue({"kind", "transport", "capabilities"}.isdisjoint(value["nodes"][0]))
        node = value["nodes"][0]
        for kind in ("host", "endpoint"):
            for transport, ip in (
                ("loopback", "127.0.0.2"), ("loopback", "::1"), ("lan", "192.168.1.4"), ("lan", "100.64.0.3"),
                ("tailscale", "100.64.0.2"), ("tailscale", "fd7a:115c:a1e0::1"),
            ):
                node.update(kind=kind, transport=transport, tailscale_ip=ip,
                            capabilities={"compute": True, "agents": False})
                self.assertEqual(p.validate_nodes_registry(value, strict_transport=True), value)
        node["capabilities"] = {}
        self.assertEqual(p.validate_nodes_registry(value), value)
        node["hub_id"] = "hub-" + "a" * 24
        self.assertEqual(p.validate_nodes_registry(value), value)

    def test_protected_transport_must_match_registry_address(self):
        value = registry()
        for transport, ips in (
            ("loopback", ("100.64.0.2", "192.168.1.2", "fd12::2", "::ffff:10.0.0.2")),
            ("tailscale", ("127.0.0.1", "::1", "100.128.0.1", "192.168.1.2", "fd12::2", "2001:db8::2")),
        ):
            for ip in ips:
                value["nodes"][0].update(transport=transport, tailscale_ip=ip)
                with self.subTest(transport=transport, ip=ip):
                    self.assertEqual(p.validate_nodes_registry(value), value)
                    with self.assertRaises(ValueError):
                        p.validate_nodes_registry(value, strict_transport=True)

    def test_optional_encryption_policy_preserves_legacy_wire_shape(self):
        fields = schema("nodes")["$defs"]["hub"]["properties"]
        self.assertEqual(fields["lan_pair_cidrs"]["default"], [])
        self.assertIs(fields["require_encryption"]["default"], False)
        value = registry()
        self.assertNotIn("require_encryption", p.validate_nodes_registry(value)["hub"])
        for option in (False, True):
            value["hub"]["require_encryption"] = option
            self.assertIs(p.validate_nodes_registry(value)["hub"]["require_encryption"], option)
            self.assertNotIn("lan_pair_cidrs", value["hub"])
        for option in (0, 1, None, "false", [], {}):
            value["hub"]["require_encryption"] = option
            with self.subTest(option=option), self.assertRaises(ValueError):
                p.validate_nodes_registry(value)

    def test_lan_pair_cidrs_is_independent_and_strict(self):
        value = registry()
        self.assertNotIn("lan_pair_cidrs", p.validate_nodes_registry(value)["hub"])
        shape = schema("nodes")["$defs"]["hub"]["properties"]["lan_pair_cidrs"]
        self.assertEqual(shape["type"], "array")
        pattern = re.compile(shape["items"]["pattern"])
        self.assertEqual(shape["items"]["type"], "string")
        private = ["10.0.0.0/8", "172.16.0.0/12", "172.31.255.255/32", "192.168.1.0/24",
                   "fc00::/7", "FD12:1234::/64", "fd12::1/128"]
        self.assertTrue(all(pattern.fullmatch(cidr) for cidr in private))
        for allowed in ([], private):
            value["hub"]["lan_pair_cidrs"] = allowed
            self.assertEqual(p.validate_nodes_registry(value), value)
            self.assertNotIn("allowed_cidrs", value["hub"])
        non_lan = ("0.0.0.0/0", "::/0", "8.8.8.0/24", "2001:4860::/32", "224.0.0.0/4", "ff00::/8",
                   "127.0.0.0/8", "::1/128", "100.64.0.0/10", "169.254.0.0/16", "fe80::/10",
                   "10.0.0.0/7", "172.0.0.0/11", "192.168.0.0/15", "fc00::/6")
        self.assertFalse(any(pattern.fullmatch(cidr) for cidr in non_lan))
        for cidrs in (None, True, "10.0.0.0/8", ("10.0.0.0/8",), [True],
                      *([cidr] for cidr in (*non_lan, "192.168.1.2/24", "fd12::1/64", "fd12:::1/128",
                                            "fd12::1%eth0/128", "10.0.0.1", "10.0.0.0/255.0.0.0"))):
            value["hub"]["lan_pair_cidrs"] = cidrs
            with self.subTest(cidrs=cidrs), self.assertRaises(ValueError):
                p.validate_nodes_registry(value)

    def test_rejects_invalid_persistent_node_v2_options(self):
        for patch in ({"kind": "ephemeral"}, {"kind": "all"}, {"kind": None}, {"kind": []},
                      {"transport": "reverse_tunnel"}, {"transport": "ssh"}, {"transport": "public"}, {"transport": True},
                      {"capabilities": []}, {"capabilities": None}, {"capabilities": {"gpu": True}},
                      {"capabilities": {"compute": 1}}, {"capabilities": {"agents": "false"}},
                      {"capabilities": {"drop": 0}}, {"capabilities": {"telemetry": None}},
                      {"compute": {}}, {"ephemeral": {}}, {"hub_id": None}, {"hub_id": "wrong/id"},
                      {"reverse_peer_id": None}, {"reverse_peer_id": "wrong/id"}):
            value = registry()
            value["nodes"][0].update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                p.validate_nodes_registry(value)

    def test_valid_agent_events(self):
        for event_type in p.EVENT_TYPES:
            value = {**event(), "type": event_type}
            if event_type == "turn.block":
                value["payload"] = {"turn_id": "t", "op": "append", "block": {"kind": "text", "text": "hi"}}
            with self.subTest(event_type=event_type):
                self.assertEqual(p.validate_agent_event(value), value)
        for event_type in THREAD_OPTIONAL_EVENTS:
            value = {**event(), "type": event_type}
            del value["thread_id"]
            with self.subTest(event_type=event_type):
                self.assertEqual(p.validate_agent_event(value), value)
            for thread_id in (None, ""):
                with self.subTest(event_type=event_type, thread_id=thread_id), self.assertRaises(ValueError):
                    p.validate_agent_event(dict(value, thread_id=thread_id))

    def test_room_events_and_stopped_turn(self):
        frame = event()
        del frame["thread_id"]
        for kind in ("room.updated", "room.paused"):
            value = dict(frame, type=kind, payload={"room_id": "r-1", "seat_id": "a", "epoch": 2})
            self.assertEqual(p.validate_agent_event(value), value)
            for invalid in ({"room_id": ""}, {"seat_id": "a/b"}, {"epoch": 0}, {"epoch": True}):
                with self.subTest(kind=kind, invalid=invalid), self.assertRaises(ValueError):
                    p.validate_agent_event(dict(value, payload=invalid))
        stopped = dict(frame, type="turn.stopped", payload={"turn_id": "t"})
        with self.assertRaises(ValueError):
            p.validate_agent_event(stopped)
        self.assertEqual(p.validate_agent_event(dict(stopped, thread_id="th"))["type"], "turn.stopped")
        finished = dict(frame, type="automation.run_finished", payload={
            "auto_id": "daily-1", "auto_name": "Daily", "run_id": "abcdef012345",
            "status": "ok", "target_kind": "room", "notify_desktop": True, "room_id": "r-1",
        })
        self.assertEqual(p.validate_agent_event(finished), finished)
        for invalid in ({"status": "running"}, {"target_kind": "other"}, {"notify_desktop": 1},
                        {"auto_id": ""}, {"run_id": ""}, {"auto_name": 123}):
            with self.subTest(auto_invalid=invalid), self.assertRaises(ValueError):
                p.validate_agent_event(dict(finished, payload=invalid))

    def test_wave_1b_blocks_and_optional_meta(self):
        self.assertTrue({"turn.block", "turn.metrics", "turn.checkpoint", "drop.clip_added", "drop.outbox_updated"}
                        <= set(p.EVENT_TYPES))
        message = {"role": "assistant", "text": "ok"}
        self.assertEqual(p.validate_message(message), message)
        blocks = [
            {"kind": "thinking", "text": "checking", "duration_ms": 5},
            {"kind": "tool_call", "call_id": "c", "name": "run", "status": "ok", "output": "x" * 65536},
            {"kind": "file_change", "status": "R", "path": "new.txt", "additions": 0},
            {"kind": "text", "text": "ok"},
        ]
        meta = {"model": "test", "effort": "high", "duration_ms": 10, "input_tokens": 1, "output_tokens": 2,
                "checkpoint_seq": 3, "files_changed": 1, "additions": 0, "deletions": 1}
        rich = dict(message, blocks=blocks, meta=meta)
        self.assertEqual(p.validate_message(rich), rich)
        self.assertEqual(set(meta), p.TurnMeta.__optional_keys__)
        self.assertEqual(p.Message.__required_keys__, {"role", "text"})
        for block in blocks:
            payload = {"turn_id": "t", "op": "upsert" if "call_id" in block else "append", "block": block}
            value = dict(event(), type="turn.block", payload=payload)
            self.assertEqual(p.validate_agent_event(value), value)
        for patch in ({"op": "replace"}, {"op": "upsert"}, {"turn_id": ""}, {"block": {"kind": "unknown"}},
                      {"op": "upsert", "block": blocks[0]}, {"op": "upsert", "block": blocks[2]},
                      {"op": "upsert", "block": dict(blocks[1], call_id="")},
                      {"block": dict(blocks[0], duration_ms=True)}, {"block": dict(blocks[1], status="finished")},
                      {"block": dict(blocks[1], output="界" * 21846)}, {"block": dict(blocks[2], status="U")}):
            with self.assertRaises(ValueError):
                p.validate_agent_event(dict(value, payload=payload | patch))
        for patch in ({"text": None}, {"meta": {"files_changed": -1}}, {"blocks": blocks * 4}):
            with self.assertRaises(ValueError):
                p.validate_message(rich | patch)

    def test_rejects_malformed_events(self):
        for changes in (
            {"seq": -1}, {"seq": True}, {"seq": 1.0}, {"ts": 1.5},
            {"ts": "2027-02-29T12:00:00Z"}, {"ts": "2028-02-29T12:00:00+00:00"},
            {"ts": "2028-02-29T12:00:60Z"}, {"node_id": "invalid.node"},
            {"adapter_id": "Unknown"}, {"type": "unknown"}, {"payload": []},
            {"thread_id": None}, {"type": "heartbeat", "thread_id": None}, {"extra": 1},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                p.validate_agent_event({**event(), **changes})
        value = event()
        del value["thread_id"]
        for event_type in p.EVENT_TYPES:
            if event_type not in THREAD_OPTIONAL_EVENTS:
                with self.subTest(event_type=event_type), self.assertRaises(ValueError):
                    p.validate_agent_event(dict(value, type=event_type))

    def test_adapter_id_validation(self):
        for aid in (*p.ADAPTER_IDS, "acp_custom-2", "x", "a" * 32):
            with self.subTest(adapter=aid):
                self.assertEqual(p.validate_adapter_id(aid), aid)
                self.assertEqual(p.validate_agent_event(dict(event(), adapter_id=aid))["adapter_id"], aid)
                data = registry()
                data["nodes"][0]["adapters"] = [aid]
                self.assertEqual(p.validate_nodes_registry(data), data)
        for aid in ("../codex", "CodeX", "a/b", "a%2fb", "a\\b", "a.b", "_a", "", "a\n", "a" * 33, True):
            with self.subTest(adapter=aid), self.assertRaises(ValueError):
                p.validate_adapter_id(aid)

    def test_turn_request_and_protocol_error(self):
        for value in ({"prompt": "Hello"}, {"prompt": "Continue", "thread_id": "thread-1", "expected_turn_seq": 0},
                      {"prompt": "Review", "execution_policy": "read_only"},
                      {"prompt": "See files", "workspace_id": "ws", "model": "sonnet",
                       "effort": "medium", "request_id": "req", "media_ids": ["upload-test", "abcd"]}):
            self.assertEqual(p.validate_turn_request(value), value)
        for value in ({}, {"prompt": False}, {"prompt": " \t"}, {"prompt": "x", "thread_id": ""},
                      {"prompt": "x", "execution_policy": "plan"}, {"prompt": "x", "execution_policy": None},
                      {"prompt": "x", "worktree_env": {}},
                      {"prompt": "x", "extra": 1}, {"prompt": "x", "expected_turn_seq": True}, {"prompt": "x", "model": " "},
                      *({"prompt": "x", "media_ids": value} for value in
                        (["../bad"], ["a/b"], ["a\\b"], ["%2f"], ["a\n"], ["abcd"] * 9, "abcd", [5]))):
            with self.subTest(value=value), self.assertRaises(ValueError):
                p.validate_turn_request(value)
        problem = p.ProtocolError(400, "invalid_request", "Invalid request")
        self.assertEqual((problem.status, problem.code, problem.message, str(problem)),
                         (400, "invalid_request", "Invalid request", "Invalid request"))


if __name__ == "__main__":
    unittest.main()
