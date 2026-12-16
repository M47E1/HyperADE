import os
import unittest
from copy import deepcopy
from email.message import Message
from pathlib import Path

from hyperade_protocol import (
    EXTENSION_TARGETS, MAX_EXT_TELEMETRY_BYTES, MAX_EXT_TELEMETRY_DEPTH, UI_SLOT_KINDS,
    ExtensionTelemetryOversized, encode_json, validate_ext_id, validate_ext_telemetry, validate_extension_manifest,
)
from hyperade_protocol._extension_runtime import ExtensionRequest, resolve_ext_dirs


class ExtensionManifestTest(unittest.TestCase):
    def setUp(self):
        self.manifest = {"schema": 1, "id": "sample-1", "name": "Sample", "version": "1.0", "target": "both",
                         "backend": "python/backend.py", "ui": {"entry": "ui/start.mjs", "style": "ui/style.css",
                         "slots": [{"kind": kind} for kind in UI_SLOT_KINDS]}}

    def test_full_contract_and_optional_fields(self):
        self.manifest["ui"]["slots"][0].update(
            id="slot_1", label="", icon="star", position="before_agents", node_scope="remote",
            order=-1, badge_endpoint="status/count")
        self.assertEqual(validate_extension_manifest(self.manifest), self.manifest)
        for target in EXTENSION_TARGETS:
            minimal = {k: v for k, v in self.manifest.items() if k not in ("backend", "ui")}
            self.assertEqual(validate_extension_manifest(dict(minimal, target=target))["target"], target)
        self.assertEqual(MAX_EXT_TELEMETRY_BYTES, 16384)
        self.assertEqual(validate_ext_id("a" * 32), "a" * 32)

    def test_reject_invalid_top_level(self):
        for patch in ({"schema": True}, {"schema": 1.0}, {"schema": 2}, {"unexpected": 1}, {"id": "x\n"},
                      {"id": "Ab"}, {"id": "a" * 33}, {"id": "../bad"}, {"name": ""}, {"name": "n" * 81},
                      {"version": []}, {"version": "v" * 33}, {"target": ["hub"]}, {"backend": None}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                validate_extension_manifest(self.manifest | patch)

    def test_v11_slots_and_default_without_manifest_rewrites(self):
        kinds = ("nav_tab", "topology_node_card", "topology_header_widget", "patch_bay_item",
                 "commander_hero_widget", "fleet_compute_card")
        self.assertEqual(UI_SLOT_KINDS, kinds)
        for kind in kinds:
            manifest = deepcopy(self.manifest)
            slot = {"kind": kind}
            manifest["ui"]["slots"] = [slot]
            self.assertEqual(validate_extension_manifest(manifest), manifest)
            self.assertNotIn("node_kind", validate_extension_manifest(manifest)["ui"]["slots"][0])
            for node_kind in ("host", "ephemeral", "endpoint", "all"):
                slot.update(node_kind=node_kind, adapter_scope=["codex", "custom_acp-2"])
                self.assertEqual(validate_extension_manifest(manifest), manifest)
            slot["adapter_scope"] = [f"adapter-{index}" for index in range(16)]
            self.assertEqual(validate_extension_manifest(manifest), manifest)

    def test_reject_invalid_v11_slot_filters(self):
        for changes in ({"node_kind": "remote"}, {"node_kind": "HOST"}, {"node_kind": None},
                        *({"adapter_scope": value} for value in
                          (None, "codex", ("codex",), [], [f"a{i}" for i in range(17)], ["codex", "codex"],
                           ["../bad"], ["Uppercase"], ["a" * 33], ["id\n"], [True], [[]]))):
            manifest = deepcopy(self.manifest)
            manifest["ui"]["slots"][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_extension_manifest(manifest)

    def test_reject_invalid_paths_and_slots(self):
        for path in ("/backend.py", "../backend.py", "a/../backend.py", "a\\backend.py",
                     "C:backend.py", "a\x00.py", "pkg//backend.py", "backend.txt"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                validate_extension_manifest(dict(self.manifest, backend=path))
        for patch in ({"entry": "index.js"}, {"entry": "ui/%2e%2e/index.js"}, {"entry": "ui/../index.js"},
                      {"style": "ui/style.js"}, {"style": "ui/a.css?x=1"}, {"extra": True},
                      {"slots": []}, {"slots": [{}]}, {"slots": [{"kind": "nav_tab"}] * 17}):
            with self.subTest(ui=patch), self.assertRaises(ValueError):
                validate_extension_manifest(dict(self.manifest, ui=self.manifest["ui"] | patch))
        for patch in ({"kind": "unknown"}, {"id": "upperCase"}, {"position": "left"}, {"node_scope": "mesh"},
                      {"order": True}, {"order": 0.5}, {"label": "x" * 41}, {"icon": "x" * 33},
                      {"badge_endpoint": "ping?k=v"}, {"badge_endpoint": "/ping"}, {"unknown": True}):
            manifest = deepcopy(self.manifest)
            manifest["ui"]["slots"][0].update(patch)
            with self.subTest(slot=patch), self.assertRaises(ValueError):
                validate_extension_manifest(manifest)

    def test_explicit_directory_resolution(self):
        value = os.pathsep.join(("first", "", "  ", "second"))
        self.assertEqual(resolve_ext_dirs(["third", Path("fourth")], {"HYPERADE_EXT_DIRS": value}),
                         tuple(map(Path, ("first", "second", "third", "fourth"))))
        self.assertEqual(resolve_ext_dirs(env={}), ())


class ExtensionRuntimeTest(unittest.TestCase):
    def test_telemetry_depth_boundary_and_detached_copy(self):
        child = []
        for _ in range(MAX_EXT_TELEMETRY_DEPTH - 2):
            child = [child]
        value = {"value": child}
        checked = validate_ext_telemetry(value)
        self.assertEqual(checked, value)
        child.append("new")
        self.assertNotEqual(checked, value)
        with self.assertRaisesRegex(ValueError, "nesting"):
            validate_ext_telemetry({"value": [child]})
        with self.assertRaisesRegex(ValueError, "nesting"):
            validate_ext_telemetry({"deep": checked})

    def test_telemetry_cycle_unsafe_types_and_exact_byte_limit(self):
        nested = {}
        nested["cycle"] = nested

        class Custom(dict):
            pass

        for bad in ([], nested, {"value": Custom()}, {"value": float("nan")}, {"value": {1: "key"}}):
            with self.subTest(kind=type(bad)), self.assertRaises(ValueError):
                validate_ext_telemetry(bad)
        data = "x" * (MAX_EXT_TELEMETRY_BYTES - len(encode_json({"v": ""})))
        self.assertEqual(validate_ext_telemetry({"v": data}), {"v": data})
        shared = [0]
        for _ in range(5):
            shared = [shared] * 10
        for oversized in ({"v": data + "x"}, {"v": "\n" * (MAX_EXT_TELEMETRY_BYTES // 2)}, {"v": shared}):
            with self.assertRaises(ExtensionTelemetryOversized):
                validate_ext_telemetry(oversized)

    def test_header_view_is_read_only_and_case_insensitive(self):
        message = Message()
        message["x-SAMPLE"] = "one"
        message["X-Another"] = "two"
        for source in (message, dict(message.items())):
            req = ExtensionRequest("GET", "sample", {}, source, b"")
            self.assertEqual(req.headers["X-Sample"], "one")
            self.assertEqual(req.headers.get("x-sample"), "one")
            self.assertIn("x-SAMPLE", req.headers)
            self.assertEqual(req.headers.get("missing", "fallback"), "fallback")
            self.assertEqual((list(req.headers), len(req.headers), dict(req.headers.items())),
                             (["x-sample", "x-another"], 2, {"x-sample": "one", "x-another": "two"}))
            with self.assertRaises(TypeError):
                req.headers["x-sample"] = "changed"
            del source["X-Another"]
            self.assertEqual(req.headers["X-Another"], "two")
