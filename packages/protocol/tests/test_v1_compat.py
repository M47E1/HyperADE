"""Executable v1 wire snapshots, independent of the current schema and TypedDicts."""

from datetime import date
import ipaddress
from pathlib import Path
import re
import sys
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE))

from hyperade_protocol import validation as wire


# Only the draft 2020-12 vocabulary used by these files. As on the wire, bool
# is not an integer and integer fields must decode as int, not float.
TYPES = {"object": (dict,), "array": (list,), "integer": (int,), "number": (int, float),
         "boolean": (bool,), "string": (str,), "null": (type(None),)}
KEYWORDS = set("""
    $schema $defs $ref title description default type const enum required properties additionalProperties
    items maxItems uniqueItems minimum maximum exclusiveMinimum minLength maxLength pattern format
    anyOf oneOf allOf if then else not
""".split())


def matches(value, rule, defs):
    if type(rule) is bool:
        return rule
    if unknown := rule.keys() - KEYWORDS:
        raise AssertionError(f"Unhandled schema keywords: {sorted(unknown)}")

    def accepts(subrule):
        return matches(value, subrule, defs)

    if "$ref" in rule and not accepts(defs[rule["$ref"].removeprefix("#/$defs/")]):
        return False
    if "type" in rule:
        types = rule["type"]
        if not any(type(value) in TYPES[t] for t in ([types] if isinstance(types, str) else types)):
            return False
    if "const" in rule and (value != rule["const"] or type(value) is not type(rule["const"])):
        return False
    if "enum" in rule and value not in rule["enum"]:
        return False
    if "anyOf" in rule and not any(map(accepts, rule["anyOf"])):
        return False
    if "oneOf" in rule and sum(map(accepts, rule["oneOf"])) != 1:
        return False
    if not all(map(accepts, rule.get("allOf", ()))):
        return False
    if "if" in rule and not accepts(rule.get("then" if accepts(rule["if"]) else "else", True)):
        return False
    if "not" in rule and accepts(rule["not"]):
        return False

    if isinstance(value, dict):
        props = rule.get("properties", {})
        extra = rule.get("additionalProperties", True)
        return (set(rule.get("required", ())) <= value.keys()
                and all(matches(v, props.get(k, extra), defs) for k, v in value.items()))
    if isinstance(value, list):
        return (len(value) <= rule.get("maxItems", len(value))
                and (not rule.get("uniqueItems") or all(v not in value[:i] for i, v in enumerate(value)))
                and all(matches(v, rule.get("items", True), defs) for v in value))
    if isinstance(value, str):
        if not rule.get("minLength", 0) <= len(value) <= rule.get("maxLength", len(value)):
            return False
        if "pattern" in rule:
            pattern = rule["pattern"]
            # Python's $ alone also matches before a final newline.
            match = re.fullmatch if pattern.startswith("^") and pattern.endswith("$") else re.search
            if not match(pattern, value):
                return False
        if "format" in rule:
            try:
                if rule["format"] == "date-time":  # The schema pattern checks the UTC time suffix.
                    date.fromisoformat(value[:10])
                else:
                    return ipaddress.ip_address(value).version == {"ipv4": 4, "ipv6": 6}[rule["format"]]
            except ValueError:
                return False
    if type(value) in (int, float):
        return (rule.get("minimum", value) <= value <= rule.get("maximum", value)
                and ("exclusiveMinimum" not in rule or value > rule["exclusiveMinimum"]))
    return True


# Each pair pins required keys first, then every supported field. Keep values
# literal even when a production constant or default happens to agree.
FILE = dict(name="x", size=1)
UPLOAD = dict(name="report.txt", size=12_000_000)
SESSION = (dict(session_id="s"), dict(session_id="upload-1"))
PEER = dict(id="a", name="A", tailscale_ip="192.0.2.1", port=1024, public_key="ed25519:" + "A" * 43 + "=")
REMOTE = dict(PEER, id="b", name="Peer B", tailscale_ip="2001:db8::2", port=18090)
LOCAL = dict(id="a", name="A", public_key=PEER["public_key"])
HELLO = dict(initiator="a", responder="b", timestamp="1", nonce="0" * 32,
             ephemeral="1" * 64, signature="2" * 128)
REPLY = dict(ephemeral="3" * 64, ttl_seconds=1, signature="4" * 128)

HUB = dict(ingress_mode="tailscale-direct")
ACCESS = dict(enabled=True, issuer="https://example.org", aud="demo", owner_email="owner@example.org")
FULL_HUB = dict(ingress_mode="cloudflare-access", listen="127.0.0.1:18089", allowed_cidrs=["192.0.2.0/24"],
                lan_pair_cidrs=["192.168.1.0/24"], require_encryption=True, cloudflare_access=ACCESS)
NODE = dict(PEER, adapters=[], drop_enabled=False)
CAPS = dict(agents=True, compute=False, telemetry=True, drop=True)
FULL_NODE = dict(REMOTE, adapters=["sample"], drop_enabled=True, icon="chip", kind="host",
                 transport="tailscale", hub_id="hub-a", reverse_peer_id="node-b", capabilities=CAPS)
STAMP = "2024-02-29T12:34:56Z"
HANDOFF = dict(schema_version=1, handoff_id="h", created_at=STAMP,
               repo_ref=dict(remote="", branch="main", base_commit="a" * 40),
               patch_sha256=None, patch_bytes=0, done_items=[], next_step="Test", open_questions=[],
               constraints=[], source_summary=dict(adapter_id="sample", turn_count=0))
FULL_HANDOFF = dict(HANDOFF, handoff_id="handoff-1", patch_sha256="b" * 64, patch_bytes=123,
                    repo_ref=dict(HANDOFF["repo_ref"], remote="https://example.org/demo.git"),
                    done_items=["Build"], open_questions=["Ready?"], constraints=["Offline"],
                    next_step="Run the suite", source_summary=dict(adapter_id="sample", turn_count=2))

TEXT = dict(kind="text", text="")
CALL = dict(kind="tool_call", call_id="c", name="build", status="running")
FULL_CALL = dict(CALL, status="ok", summary="Build", duration_ms=2.5, output="OK", truncated=False)
BLOCKS = (
    (TEXT, dict(TEXT, text="Done")),
    (dict(kind="thinking", text=""), dict(kind="thinking", text="Checking", duration_ms=1)),
    (CALL, FULL_CALL),
    (dict(kind="file_change", path="x", status="A"),
     dict(kind="file_change", path="report.txt", status="M", additions=3, deletions=1)),
)
META = dict(model="sample", effort="high", duration_ms=15.5, input_tokens=3, output_tokens=2,
            checkpoint_seq=1, files_changed=1, additions=3, deletions=1)
TURN = dict(turn_id="t", op="append", block=TEXT)
UPSERT = dict(TURN, op="upsert", block=FULL_CALL)
EVENT = dict(seq=0, ts=STAMP, node_id="a", adapter_id="sample", type="heartbeat", payload={})
BLOCK_EVENT = dict(EVENT, seq=42, thread_id="thread-1", type="turn.block", payload=UPSERT)

ROOM = dict(id="r", title="R", mode="divide", status="active", lead_seat_id=None, phase="idle",
            epoch=1, unassisted_turns=0, max_turns=1, created_at=1, updated_at=1, deleted_at=None)
SEAT = dict(id="s", room_id="r", nickname="lead", node_id="a", adapter_id="sample", workspace_id="w",
            worktree_branch=None, worktree_task_id=None, thread_id=None, permission_tier="ask",
            status="idle", is_starter=False, epoch=1, last_activity_at=None)
TASK = dict(id="t", room_id="r", title="T", description="", kind="work", status="open",
            owner_seat_id=None, needs=[], result_summary=None, epoch=1, updated_at=1)
MESSAGE = dict(id=1, room_id="r", root_id="root", from_seat_id=None, to_seat_id=None, reply_to_msg_id=None,
               room_epoch=1, kind="user", head_line="", body="", char_len=0, created_at=1)

GOLDENS = {
    "drop": {
        "initRequest": (FILE, UPLOAD),
        "initResponse": (dict(FILE, session_id="s", node_id="a", chunk_size=1),
                         dict(UPLOAD, session_id="upload-1", node_id="b", chunk_size=8_388_608)),
        "sessionRequest": SESSION,
        "finishRequest": SESSION,
        "finishResponse": (dict(FILE, ok=True, node_id="a", saved_at=1),
                           dict(UPLOAD, ok=True, node_id="b", saved_at=1_700_000_000.5)),
        "cancelRequest": SESSION,
        "cancelResponse": (dict(ok=False), dict(ok=True)),
    },
    "mesh": {
        "peer": (PEER, REMOTE),
        "pairLocal": (LOCAL, dict(LOCAL, id="hub-a", name="Local Hub")),
        "stateResponse": (dict(self=PEER, peers=[]), dict(self=PEER, peers=[REMOTE])),
        "discoverResponse": (dict(peers=[]), dict(peers=[PEER, REMOTE])),
        "pairRequest": (dict(code="000001", peer=PEER), dict(code="001234", peer=PEER, mutual_node=REMOTE)),
        "pairResponse": (dict(paired=False), dict(paired=True, local=LOCAL, peer=REMOTE, error="",
                                                 mutual=True, reverse_peer=PEER, transport="tailscale")),
        "handshakeRequest": (HELLO, dict(HELLO, timestamp="1700000000", nonce="ab" * 16)),
        "handshakeResponse": (REPLY, dict(REPLY, ttl_seconds=1800)),
        "handshakeV2Request": (
            dict(HELLO, version=2, ciphers=["chacha20-poly1305"]),
            dict(HELLO, version=2, timestamp="1700000000", nonce="ab" * 16, ciphers=["chacha20-poly1305"]),
        ),
        "handshakeV2Response": (
            dict(REPLY, version=2, cipher="chacha20-poly1305"),
            dict(REPLY, version=2, ttl_seconds=1800, cipher="chacha20-poly1305"),
        ),
    },
    "nodes": {
        "$": (dict(schema=1, hub=HUB, nodes=[]), dict(schema=1, hub=FULL_HUB, nodes=[FULL_NODE])),
        "hub": (HUB, FULL_HUB),
        "node": (NODE, FULL_NODE),
    },
    "handoff": {"$": (HANDOFF, FULL_HANDOFF)},
    "events": {
        "$": (EVENT, BLOCK_EVENT),
        "turnBlock": (TURN, UPSERT),
        "turnMeta": ({}, META),
        "message": (dict(role="user", text=""),
                    dict(id="m", role="assistant", text="Done", blocks=[full for _, full in BLOCKS], meta=META)),
    },
    "room": {
        "room": (ROOM, dict(ROOM, title="Review", mode="independent", status="deleted", lead_seat_id="s",
                            phase="synthesizing", epoch=2, max_turns=60, updated_at=3.5, deleted_at=3.5)),
        "roomSeat": (SEAT, dict(SEAT, worktree_branch="hyperade/test", worktree_task_id="t", thread_id="th",
                                execution_policy="read_only", policy_enforcement="enforced",
                                permission_tier="plan", status="busy", is_starter=True, last_activity_at=2.5)),
        "roomTask": (TASK, dict(TASK, description="Check", kind="review", status="done", owner_seat_id="s",
                                needs=["prev"], result_summary="OK", updated_at=3)),
        "roomMessage": (MESSAGE, dict(MESSAGE, id=2, from_seat_id="s", to_seat_id="b", reply_to_msg_id=1,
                                      kind="answer", head_line="OK", body="OK\nDone", char_len=7, created_at=2)),
    },
}

# Pin the enum sets independently: an invalid-value test alone would not
# detect a disappeared option or a newly admitted value.
ENUMS = {
    "hub": {"ingress_mode": "tailscale-direct cloudflare-access"},
    "node": {"kind": "host endpoint", "transport": "loopback lan tailscale"},
    "pairResponse": {"transport": "loopback lan tailscale"},
    "message": {"role": "user assistant system"},
    "tool_call": {"status": "running ok error"},
    "file_change": {"status": "A M D R"},
    "turnBlock": {"op": "append upsert"},
    "room": {"mode": "divide independent", "status": "active paused archived deleted",
             "phase": "idle running blind_collect synthesizing"},
    "roomSeat": {"permission_tier": "read_only plan ask auto_edit full_access",
                 "status": "idle busy waiting dormant removed"},
    "roomTask": {"kind": "work review", "status": "open doing need done cancelled"},
    "roomMessage": {"kind": "user peer question answer review system"},
}

VALIDATORS = {
    ("nodes", "$"): wire.validate_nodes_registry,
    ("nodes", "hub"): lambda hub: wire.validate_nodes_registry(dict(schema=1, hub=hub, nodes=[]))["hub"],
    ("nodes", "node"): lambda node: wire.validate_nodes_registry(dict(schema=1, hub=HUB, nodes=[node]))["nodes"][0],
    ("handoff", "$"): wire.validate_handoff,
    ("events", "$"): wire.validate_agent_event,
    ("events", "message"): wire.validate_message,
    ("events", "contentBlock"): wire.validate_content_block,
    ("events", "turnBlock"): lambda block: wire.validate_agent_event(dict(BLOCK_EVENT, payload=block))["payload"],
    ("events", "turnMeta"): lambda meta: wire.validate_message(dict(role="assistant", text="", meta=meta))["meta"],
    ("room", "room"): wire.validate_room,
    ("room", "roomSeat"): wire.validate_room_seat,
    ("room", "roomTask"): wire.validate_room_task,
    ("room", "roomMessage"): wire.validate_room_message,
}


class V1CompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schemas = {p.name.removesuffix(".schema.json"): wire.decode_json(p.read_bytes())
                       for p in (PACKAGE / "schemas").glob("*.json")}

    def test_schema_inventory_and_entry_points(self):
        self.assertEqual(set(self.schemas), set(GOLDENS))
        helpers = {"events": {"name", "count", "contentBlock"}, "handoff": {"items"},
                   "room": {"id", "nullableId", "epoch", "title"}}
        for name, cases in GOLDENS.items():
            with self.subTest(schema=name):
                doc = self.schemas[name]
                self.assertEqual(doc["$schema"], "https://json-schema.org/draft/2020-12/schema")
                self.assertIsInstance(doc["title"], str)
                self.assertTrue(doc["title"].strip())
                self.assertIsInstance(doc["$defs"], dict)
                expected = (set(cases) - {"$"}) | helpers.get(name, set())
                self.assertTrue(expected.issubset(doc["$defs"]))
                if "$" in cases:
                    self.assertEqual(doc["type"], "object")
                else:
                    union = doc["oneOf" if name == "room" else "anyOf"]
                    refs = {item["$ref"] for item in union}
                    roots = set(cases) - {"sessionRequest", "peer", "pairLocal"}
                    self.assertTrue({f"#/$defs/{k}" for k in roots}.issubset(refs))
                for invalid in (None, [], {}):
                    self.assertFalse(matches(invalid, doc, doc["$defs"]))

    def check_wire(self, name, key, value, valid, rule=None):
        doc = self.schemas[name]
        if rule is None:
            rule = doc if key == "$" else doc["$defs"][key]
        decoded = wire.decode_json(wire.encode_json(value))
        self.assertEqual(decoded, value)
        self.assertEqual(matches(decoded, rule, doc["$defs"]), valid, f"{name}.{key}: schema mismatch")
        if validate := VALIDATORS.get((name, key)):
            if valid:
                self.assertEqual(validate(decoded), value)
            else:
                with self.assertRaises(ValueError):
                    validate(decoded)

    def check_closed(self, name, key, rule, minimal, full):
        doc = self.schemas[name]
        shape = doc["$defs"][rule["$ref"].split("/")[-1]] if "$ref" in rule else rule
        self.assertEqual(shape["type"], "object")
        self.assertIs(shape["additionalProperties"], False)
        self.assertEqual(set(shape.get("required", ())), set(minimal))
        self.assertEqual(set(shape["properties"]), set(full))
        record = minimal["kind"] if key == "contentBlock" else key
        for field, options in ENUMS.get(record, {}).items():
            self.assertCountEqual(shape["properties"][field]["enum"], options.split())
        for value in (minimal, full):
            self.check_wire(name, key, value, True, rule)
            if name in ("drop", "mesh", "room") and key not in ("peer", "pairLocal"):
                self.assertTrue(matches(value, doc, doc["$defs"]))
        self.check_wire(name, key, dict(full, unexpected=True), False, rule)
        # Check omissions against the named message, not a union: e.g. without
        # "self", a stateResponse happens to be a legal discoverResponse.
        for field in minimal:
            with self.subTest(missing=field):
                self.check_wire(name, key, {k: v for k, v in minimal.items() if k != field}, False, rule)
        for field, value in full.items():
            with self.subTest(field=field):
                wrong = [] if isinstance(value, dict) else {}
                self.check_wire(name, key, full | {field: wrong}, False, rule)
                if "enum" in shape["properties"][field]:
                    self.check_wire(name, key, full | {field: "invalid"}, False, rule)

    def test_minimal_and_complete_records(self):
        for name, cases in GOLDENS.items():
            doc = self.schemas[name]
            for key, pair in cases.items():
                with self.subTest(schema=name, record=key):
                    rule = doc if key == "$" else doc["$defs"][key]
                    self.check_closed(name, key, rule, *pair)

    def test_inline_objects_and_content_blocks(self):
        nodes = self.schemas["nodes"]["$defs"]
        for key, rule, minimal, full in (
            ("cloudflare_access", nodes["hub"]["properties"]["cloudflare_access"], ACCESS, ACCESS),
            ("capabilities", nodes["node"]["properties"]["capabilities"], {}, CAPS),
        ):
            self.check_closed("nodes", key, rule, minimal, full)
        for key in ("repo_ref", "source_summary"):
            rule = self.schemas["handoff"]["properties"][key]
            self.check_closed("handoff", key, rule, HANDOFF[key], FULL_HANDOFF[key])
        options = self.schemas["events"]["$defs"]["contentBlock"]["oneOf"]
        by_kind = {r["properties"]["kind"]["const"]: r for r in options}
        self.assertEqual(set(by_kind), {m["kind"] for m, _ in BLOCKS})
        for minimal, full in BLOCKS:
            with self.subTest(kind=full["kind"]):
                self.check_closed("events", "contentBlock", by_kind[full["kind"]], minimal, full)
                for value in (minimal, full):
                    self.check_wire("events", "contentBlock", value, True)

    def test_event_thread_requirement_and_payload_extensions(self):
        optional = """heartbeat mesh.updated mesh.peer_paired system.update_available system.update_progress
                      drop.clip_added drop.outbox_updated extensions.updated approval.external inbox.updated
                      room.updated room.paused automation.run_finished""".split()
        required = """thread.updated turn.started turn.delta turn.approval_required turn.artifact turn.completed
                      turn.failed turn.block turn.metrics turn.checkpoint turn.stopped""".split()
        self.assertCountEqual(self.schemas["events"]["properties"]["type"]["enum"], optional + required)
        payloads = {
            "turn.checkpoint": dict(seq=1, files_changed=2, additions=3, deletions=0),
            "inbox.updated": dict(pending_count=2),
            "room.updated": dict(room_id="r", seat_id="s", epoch=1),
            "room.paused": dict(room_id="r", epoch=2),
            "automation.run_finished": dict(auto_id="a-1", auto_name="Daily", run_id="r-1",
                                            status="ok", target_kind="room", notify_desktop=True),
        }
        for kind in optional + required:
            with self.subTest(event=kind):
                event = dict(EVENT, type=kind, payload=TURN if kind == "turn.block" else {})
                self.check_wire("events", "$", event, kind in optional)
                if kind in required:
                    self.check_wire("events", "$", dict(event, thread_id="th"), True)
                payload = UPSERT if kind == "turn.block" else dict(payloads.get(kind, {}), future={"ok": True})
                self.check_wire("events", "$", dict(event, thread_id="th", payload=payload), True)

    def test_rejected_boundaries_and_conditionals(self):
        for name, key, value in (
            ("drop", "initRequest", dict(FILE, size=True)),
            ("drop", "initRequest", dict(FILE, size=0)),
            ("drop", "initRequest", dict(FILE, size=107_374_182_401)),
            ("drop", "finishResponse", dict(FILE, node_id="a", ok=True, saved_at=0)),
            ("drop", "cancelRequest", dict(session_id="")),
            ("mesh", "pairRequest", dict(peer=PEER, code="12345")),
            ("mesh", "pairRequest", dict(peer=PEER, code="123456\n")),
            ("mesh", "peer", dict(PEER, tailscale_ip="999.0.0.1")),
            ("mesh", "handshakeRequest", dict(HELLO, timestamp=1)),
            ("mesh", "handshakeRequest", dict(HELLO, nonce="z" * 32)),
            ("mesh", "handshakeResponse", dict(REPLY, ttl_seconds=0)),
            ("mesh", "handshakeV2Request", dict(HELLO, version=1, ciphers=["chacha20-poly1305"])),
            ("mesh", "handshakeV2Request", dict(HELLO, version=2, ciphers=["aes-256-gcm"])),
            ("mesh", "handshakeV2Response", dict(REPLY, version=2, cipher="aes-256-gcm")),
            ("nodes", "$", dict(schema=2, hub=HUB, nodes=[])),
            ("nodes", "$", dict(schema=1, hub=HUB, nodes=[dict(NODE, port=65536)])),
            ("nodes", "$", dict(schema=1, hub=HUB, nodes=[dict(NODE, adapters=["bad/id"])])),
            ("handoff", "$", dict(HANDOFF, schema_version=2)),
            ("handoff", "$", dict(HANDOFF, patch_sha256="a" * 63)),
            ("handoff", "$", dict(HANDOFF, done_items=["x"] * 65)),
            ("handoff", "$", dict(HANDOFF, next_step=" ")),
            ("events", "$", dict(EVENT, ts="2023-02-29T12:00:00Z")),
            ("events", "$", dict(EVENT, type="inbox.updated", payload={"pending_count": -1})),
            ("events", "$", dict(EVENT, type="room.paused", payload={"epoch": False})),
            ("events", "$", dict(EVENT, type="automation.run_finished", payload={"status": "running"})),
            ("events", "$", dict(EVENT, type="automation.run_finished", payload={"notify_desktop": 1})),
            ("events", "$", dict(EVENT, type="automation.run_finished", payload={"target_kind": "other"})),
            ("events", "$", dict(BLOCK_EVENT, type="turn.checkpoint", payload={"seq": 0})),
            ("events", "$", dict(BLOCK_EVENT, payload=dict(UPSERT, future=True))),
            ("events", "$", dict(BLOCK_EVENT, payload=dict(UPSERT, block=TEXT))),
            ("events", "message", dict(role="user", text="", blocks=[dict(CALL, output="x" * 65537)])),
            ("room", "room", dict(ROOM, max_turns=201)),
            ("room", "room", dict(ROOM, title="a\nb")),
            ("room", "room", dict(ROOM, status="deleted")),
            ("room", "room", dict(ROOM, deleted_at=2)),
            ("room", "roomTask", dict(TASK, needs=["prev", "prev"])),
            ("room", "roomMessage", dict(MESSAGE, head_line="x\n")),
        ):
            with self.subTest(schema=name, record=key, fields=str(value)[:120]):
                self.check_wire(name, key, value, False)


if __name__ == "__main__":
    unittest.main()
