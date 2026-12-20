import hashlib
import ipaddress
import json
import ntpath
import os
import runpy
import sys
import tempfile
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError
from hyperade_artifact_sandbox.policy import sensitive_segment
from hyperade_drop.fs import Directory
from hyperade_hub_gateway import extensions as hub_extensions
from hyperade_hub_gateway.extensions import (
    ExtensionStateStore, HubExtensions, extension_tree_sha256, manage_extension,
    reload_registries, validate_context_response,
)
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode, create_local_node
from hyperade_hub_gateway.server import GatewayServer, Handler
from hyperade_loopback_auth.fs import private_directory, read_private, write_private
from hyperade_node_agent import NodeApp
from hyperade_ops_dx.ext_cli import ExtCliError, list_extensions, safe_extract
from hyperade_protocol import (
    CONFIG_FIELD_TYPES, DEFAULT_MAX_JSON_BYTES, MAX_CONFIG_FIELDS, MAX_CONTEXT_REQ_BYTES, MAX_CONTEXT_TEXT_BYTES,
    encode_json, validate_extension_manifest,
)

from test_extensions_and_wallpapers import fixture
from test_hub_gateway import TOKEN, directory_link, read_events, request, running


SCHEMA = [
    {"key": "host", "label": "Host", "type": "url", "default": "https://example.test"},
    {"key": "name", "label": "Name", "type": "string", "required": True, "default": "Example"},
    {"key": "count", "label": "Count", "type": "number", "default": 3},
    {"key": "live", "label": "Live", "type": "boolean", "default": False},
    {"key": "plan", "label": "Plan", "type": "select", "default": "full",
     "options": ["basic", {"value": "full", "label": "Full"}]},
    {"key": "key", "label": "Key", "type": "secret", "description": "Owner only"},
]
PROVIDER = {"id": "docs", "label": "Docs", "trigger": "@docs", "description": "Search", "endpoint": "context"}
META = {"description": "Example", "author": "Example author", "permissions_note": "Local",
        "context_provider": PROVIDER, "config_schema": SCHEMA}
MANIFEST = {"schema": 1, "id": "example", "target": "both", "name": "Example", "version": "1", **META}
BASE = "/api/extensions/example"
RELOAD = "/api/extensions/reload"
HUB = "/api/ext/example/"
NODE = "/api/nodes/local/ext/example/"
BACKEND = """
def register(ctx, role):
    ctx.on_close(lambda: (ctx.data_dir / (role + "-closed")).touch())
    ctx.route("GET", "version", lambda req: {"version": "one", "module": __name__})
def register_hub(ctx):
    register(ctx, "hub")
def register_node(ctx):
    register(ctx, "node")
"""


class ManifestTests(unittest.TestCase):
    def test_schema_one_and_limits(self):
        self.assertEqual(CONFIG_FIELD_TYPES, ("url", "string", "number", "boolean", "select", "secret"))
        self.assertEqual((MAX_CONFIG_FIELDS, MAX_CONTEXT_REQ_BYTES, MAX_CONTEXT_TEXT_BYTES), (32, 16384, 32768))
        valid = validate_extension_manifest(MANIFEST)
        self.assertEqual(valid, MANIFEST)
        valid["config_schema"][4]["options"][1]["value"] = "changed"
        self.assertEqual(SCHEMA[4]["options"][1]["value"], "full")
        full = [dict(SCHEMA[1], key=f"field_{i}") for i in range(32)]
        for fields in ([], full):
            validate_extension_manifest(dict(MANIFEST, config_schema=fields))
        for fields in (None, {}, [None], full + [SCHEMA[0]], [SCHEMA[0]] * 2):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                validate_extension_manifest(dict(MANIFEST, config_schema=fields))
        for field in (
            {}, dict(SCHEMA[1], key="A"), dict(SCHEMA[1], key="a\n"), dict(SCHEMA[1], key="a" * 33),
            dict(SCHEMA[1], label=""), dict(SCHEMA[1], label="x" * 81), dict(SCHEMA[1], type="path"),
            dict(SCHEMA[1], required=1), dict(SCHEMA[1], extra=True), dict(SCHEMA[1], description="x" * 241),
            dict(SCHEMA[0], default="not a url"), dict(SCHEMA[1], default=1), dict(SCHEMA[2], default=True),
            dict(SCHEMA[2], default=float("inf")), dict(SCHEMA[3], default=0), dict(SCHEMA[5], default=""),
            dict(SCHEMA[4], default="other"), {"key": "a", "label": "A", "type": "select"},
            *(dict(SCHEMA[4], options=bad) for bad in ([], ["full"] * 65, [3], [{}], [{"value": "full", "label": 0}])),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_extension_manifest(dict(MANIFEST, config_schema=[field]))
        for key, limit in (("description", 500), ("author", 80), ("permissions_note", 300)):
            validate_extension_manifest(MANIFEST | {key: "x" * limit})
            with self.assertRaises(ValueError):
                validate_extension_manifest(MANIFEST | {key: "x" * (limit + 1)})
        for provider in (None, {}, dict(PROVIDER, id="UP"), dict(PROVIDER, endpoint="../escape"),
                         dict(PROVIDER, label="x" * 61), dict(PROVIDER, description="x" * 241),
                         *(dict(PROVIDER, trigger=t) for t in ("docs", "@", "@Docs", "@x\n", "@" + "a" * 32))):
            with self.subTest(provider=provider), self.assertRaises(ValueError):
                validate_extension_manifest(dict(MANIFEST, context_provider=provider))

    def test_tree_hash_is_sorted_and_cache_independent_but_rejects_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            (root / "a").mkdir(parents=True)
            (root / "a" / "b").write_bytes(b"abc")
            (root / "a.TXT").write_bytes(b"d")
            expected = hashlib.sha256(b"a.TXT\x001\x00" + hashlib.sha256(b"d").digest()
                                      + b"a/b\x003\x00" + hashlib.sha256(b"abc").digest()).hexdigest()
            self.assertEqual(extension_tree_sha256(root), expected)
            (root / "x.pyc").touch()
            (root / "__pycache__").mkdir()
            (root / "__pycache__" / "other").touch()
            self.assertEqual(extension_tree_sha256(root), expected)
            with directory_link(root / "link", root / "a"), self.assertRaises(OSError):
                extension_tree_sha256(root)
            os.link(root / "a.TXT", Path(tmp) / "hardlink")
            with self.assertRaises(OSError):
                extension_tree_sha256(root)

    def test_hash_rejects_sensitive_entries_and_case_collisions_before_open(self):
        names = (".ssh", ".Env", ".env.local", ".envrc", ".hidden-dir", ".hidden.json", "auth.json", "ssh-nodes.json",
                 "cache.sqlite-shm", "secrets.json",
                 "nodes.json", "setup.json", "NOTIFY.JSON", "a.key", "a.pem", "a.token", "a.pfx", ".git", "bad.")
        with (tempfile.TemporaryDirectory() as tmp, patch("os.scandir") as scan,
              patch("os.path.normcase", ntpath.normcase),
              patch("hyperade_hub_gateway.extensions.is_plain_local", return_value=False) as probe):
            # Metadata probes can open handles too. Supply only directory entries, never real secrets.
            with self.assertRaises(ValueError):
                extension_tree_sha256(Path(tmp) / ".ssh" / "module")
            scan.assert_not_called()
            for entries in [(name,) for name in names] + [("Code.py", "code.py")]:
                scan.return_value.__enter__.return_value = [Path(name) for name in entries]
                with self.subTest(entries=entries), self.assertRaises(ValueError):
                    extension_tree_sha256(Path(tmp))
            probe.assert_not_called()


class ExtensionV12Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "hub"
        self.data.mkdir(mode=0o700)
        self.managed = self.data / "extensions"

    def start(self, *paths, embedded=False, demo=False):
        node = create_local_node(self.data, adapters={}) if embedded else UnavailableNode()
        self.hub = Gateway(data_dir=self.data, local_node=node, ext_dirs=paths, demo=demo)
        self.server = GatewayServer(("127.0.0.1", 0), self.hub, token=TOKEN)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(running(self.server))

    def api(self, method, path, payload=None, status=200):
        code, _, body = request(self.server.server_port, method, path, payload)
        self.assertEqual(code, status, (method, path, body[:300]))
        return json.loads(body)

    def test_private_config_masking_patch_and_live_backend_view(self):
        fixture(self.root, "example", target="both", backend=BACKEND + """
def register_hub(ctx):
    initial = ctx.get_config()
    def check(req):
        cfg = ctx.get_config()
        cfg["name"] = "mutated"
        return {"initial": initial["count"], "name": ctx.get_config()["name"],
                "count": cfg["count"], "matches": cfg.get("key") == "fixture-value"}
    ctx.route("GET", "check", check)
""", **META)
        self.start(self.root / "example", embedded=True)
        row, = self.api("GET", "/api/extensions")
        self.assertEqual({k: row[k] for k in META}, META)
        self.hub.extensions.listing()[0]["config_schema"].clear()
        path = BASE + "/config"
        initial = self.api("GET", path)
        self.assertEqual(initial["schema"], SCHEMA)
        self.assertEqual(initial["values"]["key"], {"configured": False})
        self.assertEqual(initial["values"]["plan"], "full")
        values = {"name": "saved", "count": 2.5, "live": True, "plan": "basic", "key": "fixture-value"}
        saved = self.api("POST", path, {"values": values})
        self.assertEqual(saved["values"]["key"], {"configured": True})
        self.assertEqual(saved, self.api("GET", path))
        self.assertNotIn("fixture-value", str(saved))
        self.assertEqual(self.api("GET", HUB + "check"),
                         {"initial": 3, "count": 2.5, "name": "saved", "matches": True})
        self.assertEqual(self.hub.local.app.extensions._contexts["example"].get_config(), {})
        folder = self.data / "ext-data" / "example"
        public = folder / "config.json"
        private = folder / "secrets.json"
        self.assertTrue(sensitive_segment(private.name.upper()))
        normal = json.loads(read_private(public, max_bytes=2048))
        generation = normal["_generation"]
        self.assertRegex(generation, r"^[0-9a-f]{32}$")
        self.assertEqual(normal, {k: v for k, v in values.items() if k != "key"} | {"_generation": generation})
        self.assertEqual(json.loads(read_private(private, max_bytes=2048)),
                         {"key": "fixture-value", "_generation": generation,
                          "_origins": {"host": ["https", "example.test", 443]}})
        for patch_value in ({"extra": 1}, {"count": True}, {"live": 0}, {"name": []}, {"plan": "wrong"},
                            {"host": "file:///tmp"}, {"key": False}, {"key": "replacement", "count": "2"}):
            self.api("POST", path, patch_value, 400)
            self.assertEqual(self.api("GET", path), saved)
        for patch_value in ({"count": 4}, {"key": ""}):
            self.api("POST", path, patch_value)
            self.assertTrue(self.api("GET", HUB + "check")["matches"])
        self.api("POST", path, {"key": "replacement"})
        self.assertFalse(self.api("GET", HUB + "check")["matches"])
        # A manifest edit cannot reclassify a stored secret into a public string.
        store = ExtensionStateStore(self.data)
        changed = dict(MANIFEST, config_schema=[dict(SCHEMA[-1], type="string")])
        self.assertNotIn("replacement", str(store.public_config("example", changed)))
        self.assertEqual(self.api("POST", path, {"key": None})["values"]["key"], {"configured": False})
        cleared = json.loads(read_private(public, max_bytes=2048))["_generation"]
        self.assertNotEqual(cleared, generation)
        self.assertEqual(json.loads(read_private(private, max_bytes=2048)), {"_generation": cleared})

    def test_service_origin_changes_require_fresh_secrets(self):
        store = ExtensionStateStore(self.data)
        for ext_id, key in (("api-connector", "base_url"), ("local-rag", "endpoint_url"),
                            ("openai-compute", "base_url")):
            with self.subTest(ext_id=ext_id):
                path = Path(__file__).resolve().parents[3] / "modules" / ext_id / "extension.json"
                manifest = validate_extension_manifest(json.loads(path.read_bytes()))
                def save(values):
                    return store.save_config(ext_id, manifest, values)["values"]

                save({key: "https://first.test/v1", "api_key": "first"})
                save({key: "https://FIRST.test:443/v2?query=1", "api_key": ""})
                save({"timeout_sec": 9})
                self.assertEqual(store.get_config(ext_id, manifest)["api_key"], "first")
                self.assertEqual(save({key: "https://other.test"})["api_key"], {"configured": False})
                self.assertNotIn("api_key", store.get_config(ext_id, manifest))
                self.assertEqual(save({"api_key": "second", key: "https://new.test"})["api_key"], {"configured": True})
                self.assertEqual(store.get_config(ext_id, manifest)["api_key"], "second")
                self.assertEqual(save({key: "https://new.test:8443", "api_key": ""})["api_key"], {"configured": False})
                save({"api_key": "third"})
                self.assertEqual(save({key: "http://new.test:8443"})["api_key"], {"configured": False})

    def test_openai_compute_provider_label_is_not_a_service_address(self):
        store = ExtensionStateStore(self.data)
        ext_id = "openai-compute"
        path = Path(__file__).resolve().parents[3] / "modules" / ext_id / "extension.json"
        manifest = validate_extension_manifest(json.loads(path.read_bytes()))
        store.save_config(ext_id, manifest, {"base_url": "https://api.example.test/v1", "api_key": "keep"})
        for label in ("Team API (https://docs.example.test)", "https://docs.example.test", "//docs.example.test"):
            with self.subTest(label=label):
                saved = store.save_config(ext_id, manifest, {"provider_label": label})["values"]
                self.assertEqual(saved["provider_label"], label)
                self.assertEqual(saved["api_key"], {"configured": True})
                self.assertEqual(ExtensionStateStore(self.data).get_config(ext_id, manifest)["api_key"], "keep")
        private = store._config_paths(ext_id)[1]
        self.assertEqual(json.loads(private.read_bytes())["_origins"], {"base_url": ["https", "api.example.test", 443]})

    def test_string_endpoint_is_origin_bound_but_boolean_switch_is_not(self):
        store = ExtensionStateStore(self.data)
        manifest = dict(MANIFEST, config_schema=[dict(SCHEMA[1], key="service_endpoint"),
                                                 dict(SCHEMA[3], key="use_endpoint"), SCHEMA[-1]])
        store.save_config("example", manifest, {"service_endpoint": "http://example.test", "key": "original"})
        store.save_config("example", manifest, {"service_endpoint": "http://example.test:80/path", "use_endpoint": True})
        self.assertEqual(store.get_config("example", manifest)["key"], "original")
        store.save_config("example", manifest, {"service_endpoint": "http://other.test"})
        self.assertNotIn("key", store.get_config("example", manifest))
        store.save_config("example", manifest, {"service_endpoint": "//a.test", "key": "second"})
        store.save_config("example", manifest, {"service_endpoint": "//b.test"})
        self.assertNotIn("key", store.get_config("example", manifest))

    def test_config_preflight_is_read_only_and_matches_save(self):
        fields = [SCHEMA[0], SCHEMA[-1], dict(SCHEMA[1], key="service_endpoint"),
                  dict(SCHEMA[1], key="provider_label"),
                  dict(SCHEMA[4], key="region", default="local", options=[
                      "local", "manual", "//node.1", {"value": "https://one.test", "label": "One"},
                      "https://ONE.test:443/path", "https://two.test"]),
                  dict(SCHEMA[4], key="caption", options=["full", "ftp://two.test", "https://a.test:bad"])]
        self.start(fixture(self.root, "example", backend=BACKEND, config_schema=fields))
        path = BASE + "/config"
        saved = self.api("POST", path, {"key": "keep-private", "region": "https://one.test",
                                         "service_endpoint": "http://node.1/v1"})
        files = ExtensionStateStore(self.data)._config_paths("example")
        before = [f.read_bytes() for f in files]
        status = dict(host="https", service_endpoint="http", region="https")
        for patch_value, changed, overrides in (
                ({}, False, {}),
                (dict(provider_label="https://two.test", caption="ftp://two.test"), False, {}),
                (dict(host="https://EXAMPLE.test:443/path?x=1#part", region="https://ONE.test:443/path",
                      service_endpoint="HTTP://NODE.1:00080/v2"), False, {}),
                (dict(region="https://two.test"), True, {}),
                (dict(region="manual"), True, dict(region="opaque")),
                (dict(region="//node.1"), True, dict(region="//")),
                (dict(service_endpoint="ftp://node.1"), True, dict(service_endpoint="opaque")),
                (dict(host="https://[v1.fe80]:65535"), True, {}),
                *((dict(host=url), False, dict(host="invalid")) for url in (
                    "https://[v1.fe80]:0", "https://[v1.fe80]:65536", "https://[v1.fe80]:bad",
                    "http://@node.1", "ftp://node.1", "//node.1", "not a url"))):
            with self.subTest(patch=patch_value):
                self.assertEqual(self.api("POST", path, {"_preflight": patch_value}),
                                 {"origin_changed": changed, "origin_status": status | overrides})
        for invalid in (None, [], {"key": "never-preview"}, {"unknown": "value"}, {"region": "missing"}):
            self.api("POST", path, {"_preflight": invalid}, 400)
        self.assertEqual([f.read_bytes() for f in files], before)
        self.assertEqual(self.api("GET", path), saved)
        same = self.api("POST", path, {"values": {"region": "https://ONE.test:443/path"}})
        self.assertEqual(same["values"]["key"], {"configured": True})
        changed = self.api("POST", path, {"region": "https://two.test"})
        self.assertEqual(changed["values"]["key"], {"configured": False})

    def test_config_revision_guards_both_preview_and_commit(self):
        self.start(fixture(self.root, "example", backend=BACKEND, config_schema=SCHEMA))
        path = BASE + "/config"
        first = self.api("GET", path)["revision"]
        draft = {"host": "https://EXAMPLE.test:443/keep"}
        checked = self.api("POST", path, {"_revision": first, "_preflight": draft})
        self.assertEqual(checked, {"revision": first, "origin_changed": False, "origin_status": {"host": "https"}})
        # Another editor saves after the preview, including a credential for a different service.
        newer = self.api("POST", path, {"host": "https://second.test", "key": "bound"})
        self.assertNotEqual(first, newer["revision"])
        for body in ({"_preflight": draft}, draft, {"key": "stale"}):
            with self.subTest(body=body):
                error = self.api("POST", path, dict(body, _revision=first), 409)
                self.assertEqual(error["error"], "config_changed")
                self.assertEqual(self.api("GET", path), newer)
        for invalid in (None, False, 1, "", []):
            self.api("POST", path, {"_revision": invalid, "key": None}, 400)
        self.assertEqual(self.api("GET", path), newer)
        current = newer["revision"]
        self.assertTrue(self.api("POST", path, {"_revision": current, "_preflight": draft})["origin_changed"])
        saved = self.api("POST", path, dict(draft, _revision=current))
        self.assertEqual(saved["values"]["key"], {"configured": False})
        self.assertNotEqual(saved["revision"], current)
        self.assertEqual(saved, self.api("GET", path))

    def test_config_revision_covers_defaults_and_secret_only_saves(self):
        store = ExtensionStateStore(self.data)
        rev = store.save_config("example", MANIFEST, {"key": "one"})["revision"]
        other = dict(MANIFEST, config_schema=[dict(SCHEMA[0], default="http://other.test"), *SCHEMA[1:]])
        with self.assertRaises(AdapterError) as conflict:
            store.preflight_config("example", other, {}, revision=rev)
        self.assertEqual(conflict.exception.status, 409)
        store.save_config("example", MANIFEST, {"key": "two"})
        with self.assertRaises(AdapterError) as conflict:
            store.save_config("example", MANIFEST, {"key": None}, revision=rev)
        self.assertEqual(conflict.exception.status, 409)
        self.assertEqual(store.get_config("example", MANIFEST)["key"], "two")

    def test_form_origin_fixtures_match_preflight_and_real_save(self):
        cases = Path(__file__).resolve().parents[2] / "web-ui/tests/extension-origin-cases.json"
        store = ExtensionStateStore(self.data)
        for i, case in enumerate(json.loads(cases.read_bytes())):
            field = dict(case["field"], label="Service")
            key = field["key"]
            manifest = validate_extension_manifest(dict(MANIFEST, config_schema=[field, SCHEMA[-1]]))
            initial = {key: case["initial"]} if "initial" in case else {}
            for j, (value, changed, status) in enumerate(case["probes"]):
                with self.subTest(case=case["title"], value=value):
                    ext_id = f"probe-{i}-{j}"
                    store.save_config(ext_id, manifest, dict(initial, key="bound"))
                    submitted = value.strip() if field["type"] == "url" else value
                    patch_value = {key: submitted} if submitted or field["type"] == "string" else {}
                    self.assertEqual(store.preflight_config(ext_id, manifest, patch_value), {
                        "origin_changed": changed, "origin_status": {key: status} if status else {}})
                    if status == "invalid":
                        with self.assertRaises(ValueError):
                            store.save_config(ext_id, manifest, patch_value)
                    else:
                        store.save_config(ext_id, manifest, patch_value)
                    self.assertEqual(store.get_config(ext_id, manifest).get("key"), None if changed else "bound")

    def test_anomalous_string_addresses_bind_opaque_without_a_valid_default(self):
        store = ExtensionStateStore(self.data)
        manifest = dict(MANIFEST, config_schema=[dict(key="service_endpoint", type="string"), SCHEMA[-1]])
        store.save_config("example", manifest, {"key": "keep"})
        for text in ("local", "manual", "See https://docs.test for details"):
            self.assertEqual(store.save_config("example", manifest, {"service_endpoint": text})["values"]["key"],
                             {"configured": True})
        for value in ("//host.test:bad", "https://[broken", "ftp://other.test", "https:/missing", "http://a/\\b"):
            with self.subTest(value=value):
                patch_value = {"service_endpoint": value}
                status = {"service_endpoint": "opaque"}
                self.assertEqual(store.preflight_config("example", manifest, patch_value),
                                 {"origin_changed": True, "origin_status": status})
                store.save_config("example", manifest, patch_value)
                self.assertNotIn("key", store.get_config("example", manifest))
                store.save_config("example", manifest, {"key": "fresh"})
                self.assertEqual(store.preflight_config("example", manifest, patch_value),
                                 {"origin_changed": False, "origin_status": status})
                self.assertEqual(store.save_config("example", manifest, patch_value)["values"]["key"], {"configured": True})

    def test_ipvfuture_preflight_tracks_the_running_protocol_validator(self):
        lower, upper = "https://[v1.fe80]/v1", "https://[V1.fe80]/v1"
        same = "https://[v1.FE80]:443/v2"
        store = ExtensionStateStore(self.data)
        try:
            hub_extensions.validate_config_value({"type": "url"}, upper)
            accepted = True
        except ValueError:
            accepted = False
        for field in (dict(type="string"), dict(type="select", options=[lower, same, upper]), dict(type="url")):
            with self.subTest(kind=field["type"]):
                manifest = dict(MANIFEST, config_schema=[dict(field, key="endpoint"), SCHEMA[-1]])
                store.save_config("example", manifest, {"endpoint": lower, "key": "bound"})
                self.assertEqual(store.preflight_config("example", manifest, {"endpoint": same}),
                                 {"origin_changed": False, "origin_status": {"endpoint": "https"}})
                invalid = not accepted and field["type"] == "url"
                status = "https" if accepted else "invalid" if invalid else "opaque"
                self.assertEqual(store.preflight_config("example", manifest, {"endpoint": upper}),
                                 {"origin_changed": not accepted and not invalid, "origin_status": {"endpoint": status}})
                if invalid:
                    with self.assertRaises(ValueError):
                        store.save_config("example", manifest, {"endpoint": upper})
                else:
                    updated = store.save_config("example", manifest, {"endpoint": upper})
                    self.assertEqual(updated["values"]["key"], {"configured": accepted})

    def test_versioned_uppercase_ipvfuture_uses_the_same_url_validator_as_save(self):
        store = ExtensionStateStore(self.data)
        rev = store.public_config("example", MANIFEST)["revision"]
        patch_value = {"host": "http://[V1.a]/"}
        checked = store.preflight_config("example", MANIFEST, patch_value, revision=rev)
        try:
            hub_extensions.validate_config_value(SCHEMA[0], patch_value["host"])
        except ValueError:
            self.assertEqual(checked, {"revision": rev, "origin_changed": False, "origin_status": {"host": "invalid"}})
            with self.assertRaises(ValueError):
                store.save_config("example", MANIFEST, patch_value, revision=rev)
        else:
            self.assertEqual(checked, {"revision": rev, "origin_changed": True, "origin_status": {"host": "http"}})
            saved = store.save_config("example", MANIFEST, patch_value, revision=rev)
            self.assertEqual(saved["values"]["host"], patch_value["host"])

    def test_default_origin_drift_hides_secrets_and_never_rebinds_them(self):
        store = ExtensionStateStore(self.data)
        start = dict(MANIFEST, config_schema=[*SCHEMA, dict(SCHEMA[-1], key="second")])
        changed = dict(start, config_schema=[dict(SCHEMA[0], default="https://new.test"), *start["config_schema"][1:]])
        store.save_config("example", start, {"key": "old", "second": "extra"})
        with self.assertLogs(hub_extensions.__name__, "WARNING") as logs:
            config = store.get_config("example", changed)
            self.assertEqual(config["host"], "https://new.test")
            self.assertNotIn("key", config)
            self.assertNotIn("second", config)
            self.assertEqual(store.public_config("example", changed)["values"]["key"], {"configured": False})
            store.save_config("example", changed, {"count": 5, "key": ""})
        self.assertNotIn("old", str(logs.output))
        self.assertNotIn("key", store.get_config("example", changed))
        self.assertNotIn("key", store.get_config("example", start))
        store.save_config("example", start, {"key": "old", "second": "extra"})
        with self.assertLogs(hub_extensions.__name__, "WARNING"):
            store.save_config("example", changed, {"key": "fresh"})
        current = store.get_config("example", changed)
        self.assertEqual(current["key"], "fresh")
        self.assertNotIn("second", current)
        self.assertNotIn("_origins", current)
        with self.assertRaises(ValueError):
            store.save_config("example", changed, {"_origins": {}})

    def test_legacy_secret_only_cannot_follow_or_be_rebound_to_a_new_default(self):
        store = ExtensionStateStore(self.data)
        normal, private = store._config_paths("example")
        original = b'{ "key": "unbound-legacy", "other": "old-other" }'
        write_private(private, original)
        self.assertFalse(normal.exists())
        changed = dict(MANIFEST, config_schema=[dict(SCHEMA[0], default="https://new.test"),
                                               *SCHEMA[1:], dict(SCHEMA[-1], key="other")])
        with self.assertLogs(hub_extensions.__name__, "WARNING") as logs:
            self.assertNotIn("key", store.get_config("example", MANIFEST))
            self.assertFalse(normal.exists())
            for patch_values in ({"count": 5, "key": ""}, {"host": "https://new.test"}, {"count": 6}):
                config = store.get_config("example", changed)
                self.assertEqual(config["host"], "https://new.test")
                self.assertNotIn("key", config)
                self.assertNotIn("other", config)
                saved = store.save_config("example", changed, patch_values)["values"]
                self.assertEqual(saved["key"], {"configured": False})
                self.assertEqual(saved["other"], {"configured": False})
                self.assertNotIn("_unbound_secrets", saved)
                self.assertEqual(private.read_bytes(), original)
                store = ExtensionStateStore(self.data)
                self.assertNotIn("key", store.get_config("example", changed))
            self.assertEqual(store.get_config("example", changed)["count"], 6)
            with self.assertRaises(ValueError):
                store.save_config("example", changed, {"_unbound_secrets": False})
            store.save_config("example", changed, {"key": "fresh"})
        self.assertNotIn("unbound-legacy", str(logs.output))
        self.assertEqual(store.get_config("example", changed)["key"], "fresh")
        self.assertNotIn("other", store.get_config("example", changed))
        stored = json.loads(private.read_bytes())
        self.assertEqual(stored["_origins"], {"host": ["https", "new.test", 443]})
        self.assertNotIn("_unbound_secrets", json.loads(normal.read_bytes()))
        self.assertEqual(stored["_generation"], json.loads(normal.read_bytes())["_generation"])

    def test_null_removes_quarantined_secrets_from_disk_across_restarts(self):
        manifest = dict(MANIFEST, config_schema=[SCHEMA[0], dict(SCHEMA[-1], key="api_key"),
                                               dict(SCHEMA[-1], key="other")])
        for ext_id, remaining in (("single", {}), ("multiple", {"other": "still-isolated"})):
            with self.subTest(ext_id=ext_id), self.assertLogs(hub_extensions.__name__, "WARNING"):
                store = ExtensionStateStore(self.data)
                normal, private = store._config_paths(ext_id)
                original = encode_json(dict(remaining, api_key="erase-me"))
                write_private(private, original)
                self.assertFalse(normal.exists())
                if remaining:
                    store.save_config(ext_id, manifest, {"api_key": ""})
                    self.assertEqual(private.read_bytes(), original)
                saved = store.save_config(ext_id, manifest, {"api_key": None, "host": "https://pinned.test"})["values"]
                self.assertEqual(saved["api_key"], {"configured": False})
                self.assertEqual(saved["other"], {"configured": False})
                disk = json.loads(private.read_bytes())
                self.assertNotIn("api_key", disk)
                self.assertNotIn(b"erase-me", private.read_bytes())
                self.assertEqual(disk["_generation"], json.loads(normal.read_bytes())["_generation"])
                self.assertNotIn("_origins", disk)
                self.assertEqual({k: v for k, v in disk.items() if not k.startswith("_")}, remaining)
                reopened = ExtensionStateStore(self.data)
                self.assertEqual(reopened.get_config(ext_id, manifest), {"host": "https://pinned.test"})
                reopened.save_config(ext_id, manifest, {"other": None})
                self.assertEqual(set(json.loads(private.read_bytes())), {"_generation"})
                self.assertNotIn(b"still-isolated", private.read_bytes())

    def test_replacing_one_quarantined_key_never_binds_the_others(self):
        store = ExtensionStateStore(self.data)
        manifest = dict(MANIFEST, config_schema=[SCHEMA[0], SCHEMA[-1], dict(SCHEMA[-1], key="other")])
        _, private = store._config_paths("example")
        write_private(private, b'{"key":"original","other":"isolated"}')
        with self.assertLogs(hub_extensions.__name__, "WARNING"):
            store.save_config("example", manifest, {"key": "fresh", "other": ""})
        reopened = ExtensionStateStore(self.data)
        self.assertEqual(reopened.get_config("example", manifest), {"host": "https://example.test", "key": "fresh"})
        self.assertIn(b"isolated", private.read_bytes())
        reopened.save_config("example", manifest, {"other": None})
        self.assertNotIn(b"isolated", private.read_bytes())
        self.assertEqual(reopened.get_config("example", manifest)["key"], "fresh")

    def test_legacy_requires_all_service_fields_pinned_including_select_and_network_path(self):
        store = ExtensionStateStore(self.data)
        normal, private = store._config_paths("example")
        manifest = dict(MANIFEST, config_schema=[
            SCHEMA[0], dict(SCHEMA[1], key="backend", default="//first.test"),
            dict(SCHEMA[4], default="local", options=["local", {"value": "https://second.test", "label": "Remote"}]),
            SCHEMA[-1]])
        pinned = dict(host="https://pinned.test", backend="//first.test", plan="https://second.test")
        write_private(private, b'{"key":"legacy"}')
        for omitted in pinned:
            with self.subTest(omitted=omitted), self.assertLogs(hub_extensions.__name__, "WARNING"):
                write_private(normal, encode_json({k: v for k, v in pinned.items() if k != omitted}))
                self.assertNotIn("key", store.get_config("example", manifest))
        write_private(normal, encode_json(pinned))
        self.assertEqual(store.get_config("example", manifest)["key"], "legacy")
        store.save_config("example", manifest, {})
        self.assertEqual(set(json.loads(private.read_bytes())["_origins"]), set(pinned))

    def test_legacy_url_binding_and_explicit_override_of_new_default(self):
        store = ExtensionStateStore(self.data)
        normal, private = store._config_paths("example")
        write_private(normal, b'{"host":"https://pinned.test/v1"}')
        write_private(private, b'{"key":"legacy"}')
        self.assertEqual(store.get_config("example", MANIFEST)["key"], "legacy")
        store.save_config("example", MANIFEST, {"count": 5})
        changed = dict(MANIFEST, config_schema=[dict(SCHEMA[0], default="https://other.test"), *SCHEMA[1:]])
        self.assertEqual(store.get_config("example", changed)["key"], "legacy")
        raw = json.loads(private.read_bytes())
        del raw["_origins"]
        write_private(private, encode_json(raw))
        with self.assertLogs(hub_extensions.__name__, "WARNING"):
            self.assertNotIn("key", store.get_config("example", changed))

    def test_non_service_origin_fields_do_not_discard_secrets(self):
        store = ExtensionStateStore(self.data)
        manifest = dict(MANIFEST, config_schema=[
            dict(SCHEMA[4], key="data_origin"), dict(SCHEMA[1], key="log_endpoint"),
            dict(SCHEMA[4], key="title", options=["full", "https://docs.test"]), SCHEMA[1],
            dict(SCHEMA[2], key="max_url"), SCHEMA[-1]])
        store.save_config("example", manifest, {"key": "keep"})
        store.save_config("example", manifest, {"data_origin": "basic", "log_endpoint": "local", "max_url": 9})
        self.assertEqual(store.get_config("example", manifest)["key"], "keep")
        store.save_config("example", manifest, {"log_endpoint": "See https://docs.test for details",
                                                "name": "https://example.test"})
        self.assertEqual(store.get_config("example", manifest)["key"], "keep")
        # Unlike free text, a standalone URL option is a destination even when the selector is named "title".
        store.save_config("example", manifest, {"title": "https://docs.test"})
        self.assertNotIn("key", store.get_config("example", manifest))

    def test_select_distinguishes_standalone_service_addresses_from_display_text(self):
        store = ExtensionStateStore(self.data)
        caption = "Team API (https://docs.example.test)"
        manifest = dict(MANIFEST, config_schema=[
            dict(SCHEMA[4], key="caption", options=["full", caption, "https://docs.test:invalid"]),
            dict(SCHEMA[4], key="region", options=["full", "//docs.test"]), SCHEMA[-1]])
        store.save_config("example", manifest, {"key": "keep"})
        for option in (caption, "https://docs.test:invalid"):
            store.save_config("example", manifest, {"caption": option})
            self.assertEqual(store.get_config("example", manifest)["key"], "keep")
        store.save_config("example", manifest, {"region": "//docs.test"})
        self.assertNotIn("key", store.get_config("example", manifest))

    def test_service_select_and_network_path_origins_use_values_not_key_suffixes(self):
        store = ExtensionStateStore(self.data)
        selector = dict(SCHEMA[4], default="https://first.test/v1",
                        options=["https://first.test/v1", "https://FIRST.test:443/v2",
                                 {"value": "https://second.test", "label": "Second"}])
        manifest = dict(MANIFEST, config_schema=[
            selector, dict(SCHEMA[1], key="backend", default="//a.test"),
            dict(SCHEMA[4], key="data_origin", default="manual", options=["manual", "imported"]), SCHEMA[-1]])

        def save(**values):
            store.save_config("example", manifest, values)
            return store.get_config("example", manifest).get("key")

        self.assertEqual(save(key="one"), "one")
        self.assertEqual(save(data_origin="imported"), "one")
        self.assertEqual(save(plan="https://FIRST.test:443/v2", backend="//A.test/path"), "one")
        self.assertIsNone(save(plan="https://second.test"))
        self.assertEqual(save(key="two"), "two")
        self.assertIsNone(save(backend="//b.test"))
        self.assertEqual(save(key="three", backend="//[0:0:0:0:0:0:0:1]:8080"), "three")
        self.assertEqual(save(backend="//[::1]:8080/path"), "three")
        self.assertIsNone(save(backend="//[::1]:9090/path"))
        self.assertEqual(save(key="four", backend="//b.test"), "four")
        self.assertIsNone(save(backend="https://b.test"))
        self.assertEqual(save(key="five", backend="https://b.test:invalid"), "five")
        self.assertIsNone(save(backend="https://other.test:invalid"))

    def test_multiple_origins_normalize_ipv6_without_losing_scope_or_field_identity(self):
        store = ExtensionStateStore(self.data)
        manifest = dict(MANIFEST, config_schema=[SCHEMA[0], dict(SCHEMA[0], key="other"), SCHEMA[-1]])
        store.save_config("example", manifest, {"key": "keep", "host": "http://[0:0:0:0:0:0:0:1]/v1",
                                                "other": "https://[fe80:0:0:0:0:0:0:1%25LAN]/a"})
        store.save_config("example", manifest, {"host": "http://[::1]:80/v2", "other": "https://[fe80::1%25LAN]:443/b"})
        self.assertEqual(store.get_config("example", manifest)["key"], "keep")
        store.save_config("example", manifest, {"other": "https://[fe80::1%25lan]"})
        self.assertNotIn("key", store.get_config("example", manifest))
        store.save_config("example", manifest, {"key": "new"})
        store.save_config("example", manifest, {"host": "https://[fe80::1%25lan]", "other": "http://[::1]"})
        self.assertNotIn("key", store.get_config("example", manifest))

    def test_default_origin_and_multiple_secrets(self):
        store = ExtensionStateStore(self.data)
        manifest = dict(MANIFEST, config_schema=[*SCHEMA, dict(SCHEMA[-1], key="other")])
        store.save_config("example", manifest, {"key": "first", "other": "second"})
        same = store.save_config("example", manifest, {"host": "https://example.test/path"})
        self.assertEqual(same["values"]["key"], {"configured": True})
        store.save_config("example", manifest, {"host": "http://example.test", "key": "new"})
        values = store.get_config("example", manifest)
        self.assertEqual(values["key"], "new")
        self.assertNotIn("other", values)

    def test_mixed_config_generations_never_republish_stale_secrets(self):
        store = ExtensionStateStore(self.data)
        normal, private = store._config_paths("example")
        store.save_config("example", MANIFEST, {"host": "https://first.test", "key": "stale"})
        old = read_private(private, max_bytes=2048)
        store.save_config("example", MANIFEST, {"host": "https://new.test", "key": "fresh"})
        for stale in (old, b'{"key":"legacy"}'):
            with self.subTest(stale=stale), self.assertLogs(hub_extensions.__name__, "WARNING") as logs:
                write_private(private, stale)
                self.assertNotIn("key", store.get_config("example", MANIFEST))
                public = store.public_config("example", MANIFEST)["values"]
                self.assertEqual(public["key"], {"configured": False})
                self.assertEqual(public["host"], "https://new.test")
                store.save_config("example", MANIFEST, {"count": 9})
                self.assertNotIn("key", store.get_config("example", MANIFEST))
                self.assertEqual(json.loads(private.read_bytes()), {"_generation": json.loads(normal.read_bytes())["_generation"]})
                self.assertNotIn("stale", str(logs.output))
        store.save_config("example", MANIFEST, {"key": "reentered"})
        write_private(normal, b'{"host":"https://legacy.test"}')
        with self.assertLogs(hub_extensions.__name__, "WARNING"):
            self.assertNotIn("key", store.get_config("example", MANIFEST))

    def test_legacy_non_url_config_keeps_secret_and_hides_generation(self):
        store = ExtensionStateStore(self.data)
        manifest = dict(MANIFEST, config_schema=SCHEMA[1:])
        normal, private = store._config_paths("example")
        write_private(normal, b'{"count":4}')
        write_private(private, b'{"key":"legacy"}')
        self.assertEqual(store.get_config("example", manifest)["key"], "legacy")
        saved = store.save_config("example", manifest, {"name": "updated", "key": ""})
        self.assertNotIn("_generation", saved["values"])
        self.assertEqual(saved["values"]["key"], {"configured": True})
        actual = store.get_config("example", manifest)
        self.assertEqual((actual["name"], actual["count"], actual["key"]), ("updated", 4, "legacy"))
        self.assertNotIn("_generation", actual)
        self.assertEqual(json.loads(read_private(normal, max_bytes=2048))["_generation"],
                         json.loads(read_private(private, max_bytes=2048))["_generation"])
        with self.assertRaises(ValueError):
            store.save_config("example", manifest, {"_generation": "forged"})

    def test_secret_write_failure_rolls_back_public_patch(self):
        store = ExtensionStateStore(self.data)
        original = store.save_config("example", MANIFEST, {"key": "first", "count": 5})

        def fail_second(path, raw):
            if path.name == "secrets.json":
                raise PermissionError
            write_private(path, raw)

        with patch("hyperade_hub_gateway.extensions.write_private", side_effect=fail_second):
            with self.assertRaises(PermissionError):
                store.save_config("example", MANIFEST, {"key": "second", "count": 6})
            store.save_config("example", MANIFEST, {"key": ""})
        self.assertEqual(store.public_config("example", MANIFEST), original)
        self.assertEqual(store.get_config("example", MANIFEST)["key"], "first")

    def _assert_official_grants(self):
        self.assertEqual(self.hub.extensions.policy.granted_capabilities, {
            "quota-panel": ("usage.read",),
            "bot-bridge": ("status.read", "inbox.read", "inbox.resolve", "webhook.inbound"),
        })
        self.assertTrue(self.hub.extensions.accepts_bot_inbound())
        self.api("GET", "/api/ext/quota-panel/summary")
        self.api("GET", "/api/ext/bot-bridge/config")

    def test_official_source_grants(self):
        modules = Path(__file__).resolve().parents[3] / "modules"
        self.start(modules / "quota-panel", modules / "bot-bridge")
        self._assert_official_grants()

    def test_model_gateway_invalid_host_timeout_does_not_block_settings(self):
        self.start(Path(__file__).resolve().parents[3] / "modules" / "model-gateway")
        path = self.data / "ext-data" / "model-gateway" / "config.json"
        base = "/api/ext/model-gateway/"
        channel = {"id": "main", "base_url": "https://one.example.test/v1"}
        for value in (0, 61, -5, "bad", True, None):
            with self.subTest(value=value):
                raw = encode_json({"timeout_s": value})
                write_private(path, raw)
                self.assertEqual(self.api("GET", base + "config")["default_timeout_s"], 30)
                saved = self.api("POST", base + "config", {"channels": [channel]})
                self.assertEqual(saved["default_timeout_s"], 30)
                self.assertEqual(saved["channels"][0]["timeout_s"], 30)
                active = self.api("POST", base + "active", {"active_channel": "main"})
                self.assertEqual(active["default_timeout_s"], 30)
                self.assertEqual(active["active_channel"], "main")
                body = {"channels": [dict(channel, timeout_s=value)]}
                self.assertEqual(self.api("POST", base + "config", body, 400), {"error": "invalid_config"})
                self.assertEqual(path.read_bytes(), raw)
        for raw in (b'{"enabled":"bad"}', b'{"timeout_s":', b'{"timeout_s":NaN}'):
            write_private(path, raw)
            for method, body in (("GET", None), ("POST", {"channels": [channel]})):
                self.assertEqual(self.api(method, base + "config", body, 503), {"error": "configuration_unavailable"})
            self.assertEqual(path.read_bytes(), raw)

    def test_model_gateway_persisted_timeout_can_be_repaired(self):
        self.start(Path(__file__).resolve().parents[3] / "modules" / "model-gateway")
        ctx = self.hub.extensions._contexts["model-gateway"]
        path = "/api/ext/model-gateway/config"
        channel = {"id": "main", "base_url": "https://one.example.test/v1"}
        for value in (61, "bad", True, None):
            with self.subTest(value=value):
                raw = encode_json({"channels": [dict(channel, timeout_s=value)], "revision": 7})
                ctx.write_private("channels.json", raw)
                self.assertEqual(self.api("GET", path)["channels"][0]["timeout_s"], 30)
                self.assertEqual(ctx.read_private("channels.json"), raw)
                repair = {"channels": [{"id": "main", "timeout_s": 15}], "expected_revision": 7}
                self.assertEqual(self.api("POST", path, repair)["revision"], 8)
                self.assertEqual(json.loads(ctx.read_private("channels.json"))["channels"][0]["timeout_s"], 15)
                ctx.write_private("channels.json", raw)
                active = self.api("POST", "/api/ext/model-gateway/active", {"active_channel": "main"})
                self.assertEqual(active["active_channel"], "main")
                self.assertEqual(active["channels"][0]["timeout_s"], 30)
        for bad in ({"revision": -1, "channels": [channel]}, {"channels": [channel, channel]},
                    {"channels": [dict(channel, base_url="invalid")]}):
            ctx.write_private("channels.json", encode_json(bad))
            self.assertEqual(self.api("GET", path, status=503), {"error": "configuration_unavailable"})

    def test_model_gateway_rejects_nonstandard_json_constants_without_overwrite(self):
        self.start(Path(__file__).resolve().parents[3] / "modules" / "model-gateway")
        ctx = self.hub.extensions._contexts["model-gateway"]
        path = "/api/ext/model-gateway/config"
        for constant in (b"NaN", b"Infinity", b"-Infinity"):
            with self.subTest(constant=constant):
                raw = (b'{"channels":[{"id":"main","base_url":"https://one.example.test/v1",'
                       b'"timeout_s":' + constant + b'}],"revision":1}')
                ctx.write_private("channels.json", raw)
                for method, body in (("GET", None), ("POST", {"channels": []})):
                    self.assertEqual(self.api(method, path, body, 503), {"error": "configuration_unavailable"})
                    self.assertEqual(ctx.read_private("channels.json"), raw)

    def test_official_archive_grants_require_exact_tree_and_separate_trust(self):
        repo = Path(__file__).resolve().parents[3]
        archives = self.root / "archives"
        with patch.object(sys, "path", sys.path.copy()):
            build_modules = runpy.run_path(str(repo / "scripts/build_modules.py"))["build_modules"]
            build_modules(repo / "modules", archives, self.root / "registry.json")
        routes = {"quota-panel": "summary", "bot-bridge": "config"}
        for name in routes:
            archive, = archives.glob(f"hyperade-mod-{name}-*.tar.gz")
            dest = self.managed / name
            dest.mkdir(parents=True)
            safe_extract(archive.read_bytes(), archive.name, dest, ext_id=name)
            self.assertEqual((dest / "LICENSE").read_bytes(), (repo / "LICENSE").read_bytes().replace(b"\r\n", b"\n"))

        def enable(name, digest, status=200, *, accept_warnings=False):
            payload = {"enabled": True, "confirm_trust_sha256": digest}
            if accept_warnings:
                payload["accept_warnings"] = True
            self.api("POST", f"/api/extensions/{name}/toggle", payload, status)

        self.start()
        self.assertFalse(self.hub.extensions.policy.granted_capabilities)
        for name in routes:
            source = extension_tree_sha256(repo / "modules" / name)
            packaged = extension_tree_sha256(self.managed / name)
            pins = hub_extensions._OFFICIAL_DIR_SHA256[name]
            self.assertIsInstance(pins, frozenset)
            self.assertNotEqual(source, packaged)
            self.assertEqual(pins, {source, packaged})
            needs_warn = name == "bot-bridge"
            enable(name, source, 409, accept_warnings=needs_warn)  # An official source pin cannot confirm a different tree.
            if needs_warn:
                enable(name, packaged, 409)  # Outbound network imports require explicit warning confirmation.
            enable(name, packaged, accept_warnings=needs_warn)
        self._assert_official_grants()

        for name, route in routes.items():
            dest = self.managed / name
            needs_warn = name == "bot-bridge"
            for path in sorted(dest.rglob("*")):
                if not path.is_file():
                    continue
                with self.subTest(module=name, file=path.relative_to(dest)):
                    original = path.read_bytes()
                    try:
                        # Keep code and JSON valid: even renewed ordinary trust must not restore grants.
                        path.write_bytes(original + b"\n")
                        enable(name, extension_tree_sha256(dest), accept_warnings=needs_warn)
                        self.assertEqual(self.hub.extensions.policy.granted_capabilities[name], ())
                        self.api("GET", f"/api/ext/{name}/{route}", status=403)
                    finally:
                        path.write_bytes(original)
            enable(name, extension_tree_sha256(dest), accept_warnings=needs_warn)
        self._assert_official_grants()

    def test_managed_trust_on_both_roles_and_reconfirmation_after_edit(self):
        marker = self.data / "executed"
        source = 'from pathlib import Path\n(Path(__file__).parents[2] / "executed").touch()\n' + BACKEND
        ext = fixture(self.managed, "example", target="both", backend=source,
                      ui={"entry": "ui/index.js", "slots": [{"kind": "nav_tab"}]})
        (ext / "ui").mkdir()
        asset = ext / "ui" / "index.js"
        asset.write_bytes(b"export {};")
        route = "/api/ext-assets/example/ui/index.js"
        self.start(embedded=True)
        original = extension_tree_sha256(ext)
        for rows in self.hub._extension_state().values():
            row, = rows
            self.assertEqual((row["status"], row["enabled"], row["sha256"]), ("disabled", False, original))
            self.assertNotIn("ui", row)
        self.assertFalse(marker.exists())
        self.api("GET", route, status=404)
        for payload in ({"enabled": True}, {"enabled": True, "confirm_trust_sha256": "0" * 64}):
            self.assertEqual(self.api("POST", BASE + "/toggle", payload, 409)["sha256"], original)
            self.assertFalse(marker.exists())
        enable = {"enabled": True, "confirm_trust_sha256": original}
        self.api("POST", BASE + "/toggle", enable)
        self.assertTrue(marker.exists())
        self.assertEqual(json.loads(read_private(self.data / "extensions.state.json", max_bytes=2048)),
                         {"example": {"enabled": True, "trusted_sha256": original, "warnings_accepted": False}})
        self.assertEqual(request(self.server.server_port, "GET", route)[0], 200)
        for base in (HUB, NODE):
            self.assertEqual(self.api("GET", base + "version")["version"], "one")
        marker.unlink()
        asset.write_bytes(b"changed")
        self.api("GET", route, status=404)
        (ext / "backend.py").write_text(source.replace('"one"', '"two"'), encoding="utf-8")
        current = extension_tree_sha256(ext)
        self.assertNotEqual(current, original)
        result = self.api("POST", RELOAD, {})
        for rows in result.values():
            row, = rows
            self.assertEqual((row["status"], row["trusted"], row["managed"], row["sha256"], row["needs_trust_confirmation"]),
                             ("untrusted", False, True, current, True))
        for payload in (enable, {"enabled": True}):
            self.api("POST", BASE + "/toggle", payload, 409)
        for base in (HUB, NODE):
            self.api("GET", base + "version", status=404)
        self.assertFalse(marker.exists())
        self.api("POST", BASE + "/toggle", dict(enable, confirm_trust_sha256=current))
        for base in (HUB, NODE):
            self.assertEqual(self.api("GET", base + "version")["version"], "two")
        self.api("POST", BASE + "/toggle", {"enabled": False})
        for base in (HUB, NODE):
            self.api("GET", base + "version", status=404)
        self.api("POST", BASE + "/toggle", {"enabled": True})
        self.assertEqual(self.api("GET", HUB + "version")["version"], "two")

    def test_managed_cli_alias_and_cold_restart_never_bypass_the_pin(self):
        ext = fixture(self.managed, "example", target="both", backend=BACKEND)
        def start():
            return Gateway(data_dir=self.data, ext_dirs=(ext,), local_node=create_local_node(self.data, adapters={}))

        with closing(start()) as hub:
            row, = hub.extensions.listing()
            self.assertEqual(row["status"], "disabled")
            hub.toggle_extension("example", {"enabled": True, "confirm_trust_sha256": row["sha256"]})
        with closing(start()) as hub:
            for rows in hub._extension_state().values():
                self.assertEqual([row["status"] for row in rows], ["active"])
        (ext / "backend.py").write_text("raise AssertionError('must not import')", encoding="utf-8")
        with closing(start()) as hub:
            for rows in hub._extension_state().values():
                self.assertEqual([row["status"] for row in rows], ["untrusted"])

    def test_cli_module_does_not_authorize_separately_discovered_gui_child(self):
        parent = fixture(self.root, "parent", target="both", backend=BACKEND)
        child = parent / "example"
        with private_directory(child, create=True):
            write_private(child / "extension.json", encode_json(dict(MANIFEST, backend="backend.py")))
            write_private(child / "backend.py", BACKEND.encode())
        self.start(parent, embedded=True)
        state = self.api("POST", "/api/setup/ext-dirs", {"action": "add", "path": str(child)})
        for rows in state["extensions"].values():
            self.assertEqual({r["id"]: r["status"] for r in rows}, {"parent": "active", "example": "disabled"})
        for base in (HUB, NODE):
            self.api("GET", base + "version", status=404)

    def test_pinned_names_follow_windows_case_without_changing_the_hash(self):
        ext = fixture(self.managed, "example", backend=BACKEND)
        (ext / "Mixed.txt").write_bytes(b"data")
        digest = extension_tree_sha256(ext)
        self.start()
        with patch("os.path.normcase", ntpath.normcase):
            self.api("POST", BASE + "/toggle", {"enabled": True, "confirm_trust_sha256": digest})
            # Model a case-insensitive reader even on a case-sensitive test filesystem.
            _, read = self.hub.extensions.policy.checked(ext, lambda path, limit: b"data"[:limit])
            self.assertEqual(read(ext / "MIXED.txt", 4), b"data")
            with self.assertRaises(OSError):
                read(ext / "mixed.txt", 3)

    def test_embedded_node_defers_code_execution_but_standalone_still_loads(self):
        source = 'from pathlib import Path\n(Path(__file__).parents[1] / "imported").touch()\n' + BACKEND
        ext = fixture(self.root, "example", target="node", backend=source)
        with closing(create_local_node(self.data, adapters={}, ext_dirs=(ext,))) as node:
            self.assertIsNone(node.app.extensions)
            self.assertFalse((self.root / "imported").exists())
        with closing(NodeApp(data_dir=self.root / "standalone", adapters={}, ext_dirs=(ext,))) as app:
            self.assertEqual(app.extensions.listing()[0]["status"], "active")
            self.assertTrue((self.root / "imported").exists())

    def test_explicit_stale_or_null_confirmation_cannot_reuse_a_valid_pin(self):
        ext = fixture(self.managed, "example", backend=BACKEND)
        self.start()
        path = BASE + "/toggle"
        self.api("POST", path, {"enabled": True, "confirm_trust_sha256": extension_tree_sha256(ext)})
        self.api("POST", path, {"enabled": False, "confirm_trust_sha256": "0" * 64}, 409)
        self.assertEqual(self.api("GET", HUB + "version")["version"], "one")
        self.api("POST", path, {"enabled": False})
        for invalid in (False, 1, [], "a" * 63, "A" * 64, "g" * 64):
            self.api("POST", path, {"enabled": True, "confirm_trust_sha256": invalid}, 400)
        for stale in (None, "0" * 64):
            result = self.api("POST", path, {"enabled": True, "confirm_trust_sha256": stale}, 409)
            self.assertEqual(result["error"], "trust_confirmation_required")
        self.api("GET", HUB + "version", status=404)
        self.api("POST", path, {"enabled": True})
        self.assertEqual(self.api("GET", HUB + "version")["version"], "one")

    def test_gui_node_only_module_is_listed_but_needs_consent_and_cannot_be_deleted(self):
        ext = self.root / "gui"
        with private_directory(ext, create=True):
            manifest = dict(MANIFEST, target="node", backend="backend.py")
            write_private(ext / "extension.json", encode_json(manifest))
            write_private(ext / "backend.py", BACKEND.encode())
        self.start(embedded=True)
        self.api("POST", "/api/setup/ext-dirs", {"action": "add", "path": str(ext)})
        row, = self.api("GET", "/api/extensions")
        self.assertEqual((row["target"], row["status"]), ("node", "disabled"))
        self.api("GET", NODE + "version", status=404)
        self.api("POST", BASE + "/toggle", {"enabled": True, "confirm_trust_sha256": row["sha256"]})
        self.assertEqual(self.api("GET", NODE + "version")["version"], "one")
        self.api("DELETE", BASE, status=403)
        self.assertTrue((ext / "backend.py").is_file())

    def test_cli_hot_reload_closes_both_and_sends_a_replayable_event(self):
        ext = fixture(self.root / "cli-root", "example", target="both", backend=BACKEND)
        self.start(self.root / "cli-root", embedded=True)
        modules = {base: self.api("GET", base + "version")["module"] for base in (HUB, NODE)}
        old = self.hub.local.app.extensions
        since = self.hub.log.cursor()
        # Unchanged external CLI extension reloads cleanly with its initial directory SHA-256 binding.
        self.api("POST", RELOAD)
        self.assertTrue(old.closed.is_set())
        self.assertTrue((self.data / "ext" / "example" / "hub-closed").exists())
        self.assertTrue((self.hub.local.app.data_dir / "ext" / "example" / "node-closed").exists())
        for base in (HUB, NODE):
            result = self.api("GET", base + "version")
            self.assertNotEqual(modules[base], result["module"])
            self.assertEqual(result["version"], "one")
        event, = read_events(self.server.server_port, f"/api/events?since={since}", 1)
        self.assertEqual((event["type"], event["payload"]),
                         ("extensions.updated", {"reason": "reload", "version": 1}))
        # Modifying backend.py (even preserving mtime) blocks automatic reload until explicitly confirmed.
        old2 = self.hub.local.app.extensions
        backend = ext / "backend.py"
        stamp = backend.stat()
        backend.write_text(BACKEND.replace('"one"', '"two"'), encoding="utf-8")
        os.utime(backend, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        new_sha = extension_tree_sha256(ext)
        reloaded = self.api("POST", RELOAD)
        self.assertTrue(old2.closed.is_set())
        for rows in reloaded.values():
            row, = rows
            self.assertEqual((row["status"], row["enabled"], row["trusted"], row["sha256"], row["needs_trust_confirmation"]),
                             ("untrusted", False, False, new_sha, True))
        for base in (HUB, NODE):
            self.api("GET", base + "version", status=404)
        # Explicit toggle without SHA fails with 409; confirming the new SHA enables version "two".
        prompt = self.api("POST", BASE + "/toggle", {"enabled": True}, 409)
        self.assertEqual(prompt["sha256"], new_sha)
        self.api("POST", BASE + "/toggle", {"enabled": True, "confirm_trust_sha256": new_sha})
        for base in (HUB, NODE):
            self.assertEqual(self.api("GET", base + "version")["version"], "two")
        # Subsequent edit revokes routes on stale toggle.
        backend.write_text(BACKEND, encoding="utf-8")
        self.api("POST", BASE + "/toggle", {"enabled": True}, 409)
        for base in (HUB, NODE):
            self.api("GET", base + "version", status=404)
        # A brand-new external extension added after startup is never implicitly loaded on reload.
        fixture(self.root / "cli-root", "late", target="both", backend=BACKEND)
        after_late = self.api("POST", RELOAD)
        for rows in after_late.values():
            late_row = next(r for r in rows if r["id"] == "late")
            self.assertEqual((late_row["status"], late_row["enabled"], late_row["needs_trust_confirmation"]),
                             ("disabled", False, True))
        self.api("GET", "/api/ext/late/version", status=404)

    def test_delete_only_direct_managed_children(self):
        external = fixture(self.root, "external", backend=BACKEND)
        ext = fixture(self.managed, "example", backend=BACKEND)
        (ext / "sub").mkdir()
        (ext / "sub" / "data").touch()
        self.start(external)
        self.assertEqual(self.api("DELETE", "/api/extensions/external", status=403), {"error": "forbidden"})
        with directory_link(ext / "escape", external):
            self.api("DELETE", BASE, status=403)
            self.assertTrue((ext / "extension.json").exists())
        self.api("DELETE", BASE)
        self.assertFalse(ext.exists())
        self.assertTrue((external / "backend.py").is_file())
        rows = self.api("GET", "/api/extensions")
        self.assertEqual([(row["id"], row["managed"]) for row in rows], [("external", False)])

    def test_delete_checks_identity_before_cleanup_and_reloads_after_failure(self):
        ext = fixture(self.managed, "example", target="both", backend=BACKEND)
        self.start(embedded=True)
        enable = {"enabled": True, "confirm_trust_sha256": extension_tree_sha256(ext)}
        self.api("POST", BASE + "/toggle", enable)
        with (patch.object(Directory, "same_location", side_effect=OSError("moved")),
              patch("hyperade_hub_gateway.extensions._remove_contents") as remove):
            self.api("DELETE", BASE, status=403)
            remove.assert_not_called()
        self.api("POST", BASE + "/toggle", enable)
        old_hub, old_node = self.hub.extensions, self.hub.local.app.extensions
        with patch("hyperade_hub_gateway.extensions._remove_contents", side_effect=OSError("busy")):
            self.api("DELETE", BASE, status=403)
        self.assertFalse(old_hub._contexts)
        self.assertTrue(old_node.closed.is_set())
        self.assertEqual(ExtensionStateStore(self.data).load()["example"],
                         {"enabled": False, "trusted_sha256": "", "warnings_accepted": False})
        for base in (HUB, NODE):
            self.api("GET", base + "version", status=404)

    def test_context_bounds_shape_redaction_and_other_routes(self):
        ext = fixture(self.root, "example", context_provider=PROVIDER, backend="""
import json
def register_hub(ctx):
    def context(req):
        query = json.loads(req.body)["query"]
        if query == "bad":
            return {"items": [{"title": 42}]}
        return {"items": [{"title": "T", "source": "S", "snippet": "é" * 16383},
                          {"title": "", "source": "", "snippet": "!" if query == "over" else ""}]}
    ctx.route("POST", "context", context)
    ctx.route("POST", "raw", lambda req: {"size": len(req.body)})
""")
        self.start(ext)
        path = HUB + "context"
        payload = {"query": "", "workspace_id": "docs", "max_items": 100}
        payload["query"] = "x" * (MAX_CONTEXT_REQ_BYTES - len(encode_json(payload)))
        body = encode_json(payload)
        self.assertEqual(len(body), MAX_CONTEXT_REQ_BYTES)
        self.assertEqual(len(self.api("POST", path, body)["items"][0]["snippet"]), 16383)
        ctx = self.hub.extensions._contexts["example"]
        with patch.object(ctx, "_dispatch", wraps=ctx._dispatch) as dispatch:
            self.api("POST", path, body + b" ", 413)
            for invalid in (b"not-json", b"[]", {}, {"query": ""}, {"query": " "}, {"query": 1},
                            {"query": "q", "extra": 1}, {"query": "q", "workspace_id": ""},
                            {"query": "q", "workspace_id": None},
                            *({"query": "q", "max_items": n} for n in (True, 0, 101, 1.5, "1"))):
                with self.subTest(invalid=invalid):
                    self.assertEqual(self.api("POST", path, invalid, 400), {"error": "invalid_request"})
            dispatch.assert_not_called()
        self.assertEqual(self.api("POST", HUB + "raw", body + b"!"), {"size": len(body) + 1})
        for query in ("bad", "over"):
            self.assertEqual(self.api("POST", path, {"query": query}, 502), {"error": "invalid_context_response"})
        item = {"title": "T", "source": "S", "snippet": "Bearer fixture"}
        for bad in ([], {}, {"items": {}}, {"items": [None]}, {"items": [dict(item, extra="x")]},
                    {"items": [dict(item, source=42)]}, {"items": [], "extra": "x"}):
            self.assertEqual(validate_context_response(200, {}, encode_json(bad))[0], 502)
        status, _, raw = validate_context_response(200, {}, encode_json({"items": [item]}))
        self.assertEqual(status, 200)
        self.assertNotIn(b"fixture", raw)

    def test_management_routes_are_local_owner_only_and_disabled_in_demo(self):
        self.start()
        routes = (("GET", BASE + "/config"), ("POST", BASE + "/config"), ("GET", BASE + "/scan"),
                  ("POST", RELOAD), ("POST", BASE + "/toggle"), ("DELETE", BASE))
        with running(self.server.tunnel_listener(0, "hub.example.test", Mock())) as tunnel:
            for method, path in routes:
                body = {} if method == "POST" else None
                self.assertEqual(request(self.server.server_port, method, path, body, auth=False)[0], 401)
                status, _, raw = request(tunnel.server_port, method, path, body, {"Host": "hub.example.test"})
                self.assertEqual((status, json.loads(raw)), (403, {"error": "local_setup_only"}))
                with patch.object(Handler, "_ingress", return_value=ipaddress.ip_address("100.64.0.2")):
                    self.api(method, path, body, 403)
        self.hub.toggle_demo(True)
        self.assertEqual(self.api("GET", "/api/extensions"), [])
        for method, path in routes:
            self.api(method, path, {} if method == "POST" else None, 409)

    def test_scan_endpoint_returns_bound_evidence_and_rejects_unsafe_trees(self):
        external = fixture(self.root, "external", backend=BACKEND, permissions_note="External read")
        ext = fixture(self.managed, "example", target="hub", backend="import urllib.request\n" + BACKEND,
                      permissions_note="Local note")
        (ext / "ui").mkdir()
        (ext / "ui" / "index.js").write_text("export {};\n", encoding="utf-8")
        self.start(external)
        listed = {row["id"]: row for row in self.api("GET", "/api/extensions")}
        self.assertIs(listed["external"]["managed"], False)
        self.assertIs(listed["example"]["managed"], True)

        expected_sha = extension_tree_sha256(ext)
        status, _, raw = request(self.server.server_port, "GET", BASE + "/scan")
        self.assertEqual(status, 200)
        self.assertNotIn(str(self.root).encode("utf-8"), raw)
        report = json.loads(raw)
        def _has_root(node):
            if isinstance(node, str):
                return str(self.root) in node
            if isinstance(node, list):
                return any(_has_root(v) for v in node)
            if isinstance(node, dict):
                return any(_has_root(k) or _has_root(v) for k, v in node.items())
            return False
        self.assertFalse(_has_root(report))
        self.assertEqual(report["id"], "example")
        self.assertEqual(report["name"], "example")
        self.assertEqual(report["sha256"], expected_sha)
        self.assertEqual(report["permissions_note"], "Local note")
        self.assertEqual(report["files"], ["backend.py", "extension.json", "ui/index.js"])
        self.assertIs(report["ok"], True)
        self.assertTrue(any(f["severity"] == "warning" and f["code"] == "network_import" for f in report["findings"]))

        # Manifest edits on disk are reflected directly from the scanned bytes and bound to the new SHA-256.
        manifest_path = ext / "extension.json"
        updated_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        updated_manifest["permissions_note"] = "Updated note"
        updated_manifest["version"] = "2.0.0"
        manifest_path.write_text(json.dumps(updated_manifest), encoding="utf-8")
        (ext / "backend.py").write_text("def register_hub(ctx):\n    eval('1')\n", encoding="utf-8")
        err_report = self.api("GET", BASE + "/scan")
        self.assertEqual(err_report["sha256"], extension_tree_sha256(ext))
        self.assertEqual(err_report["permissions_note"], "Updated note")
        self.assertEqual(err_report["version"], "2.0.0")
        self.assertIs(err_report["ok"], False)
        self.assertTrue(any(f["severity"] == "error" and f["code"] == "dynamic_exec" for f in err_report["findings"]))

        # Unknown ID, bad methods, query string, and unsafe/drifted trees are rejected.
        self.api("GET", "/api/extensions/missing/scan", status=404)
        self.api("POST", BASE + "/scan", {}, status=405)
        self.assertEqual(request(self.server.server_port, "HEAD", BASE + "/scan")[0], 405)
        self.api("GET", BASE + "/scan?x=1", status=400)
        self.assertEqual(request(self.server.server_port, "GET", BASE + "/scan",
                                 None, {"Authorization": "Bearer scoped-token"}, auth=False)[0], 401)
        with patch("hyperade_hub_gateway.extensions.extension_tree_sha256", return_value="0" * 64):
            self.assertEqual(self.api("GET", BASE + "/scan", status=403), {"error": "unsafe_extension_tree"})
        with directory_link(ext / "escape", external):
            self.assertEqual(self.api("GET", BASE + "/scan", status=403), {"error": "unsafe_extension_tree"})

    def test_reload_single_snapshot_retries_on_drift_and_preserves_active_pair(self):
        ext = fixture(self.managed, "example", target="both", backend=BACKEND)
        self.start(embedded=True)
        sha = extension_tree_sha256(ext)
        self.api("POST", BASE + "/toggle", {"enabled": True, "confirm_trust_sha256": sha})
        self.assertEqual(self.api("GET", HUB + "version")["version"], "one")
        self.assertEqual(self.api("GET", NODE + "version")["version"], "one")

        orig_hub_init = HubExtensions.__init__
        orig_load = ExtensionStateStore.load
        hub_init_calls = 0
        hub_seen_statuses = []
        disk_loads = 0
        lock_held_during_init = []

        def spy_load(store_self):
            nonlocal disk_loads
            disk_loads += 1
            return orig_load(store_self)

        def drifted_hub_init(self_reg, hub, paths, *, policy):
            nonlocal hub_init_calls
            hub_init_calls += 1
            held = getattr(hub_extensions._STATE_LOCK_DEPTH, "counts", {})
            lock_held_during_init.append(bool(any(held.values())))
            if hub_init_calls == 1:
                # Concurrent CLI disable between NodeExtensions and HubExtensions construction.
                ExtensionStateStore(self.data).toggle("example", ext, {"enabled": False})
            orig_hub_init(self_reg, hub, paths, policy=policy)
            hub_seen_statuses.append(self_reg.listing()[0]["status"])

        with (patch.object(HubExtensions, "__init__", drifted_hub_init),
              patch.object(ExtensionStateStore, "load", spy_load)):
            result = self.api("POST", RELOAD, {})
        self.assertEqual(hub_init_calls, 2)
        self.assertEqual(lock_held_during_init, [False, False])
        # First attempt saw the pre-disable snapshot for Hub (no split); retry converged both to disabled.
        self.assertEqual(hub_seen_statuses, ["active", "disabled"])
        self.assertEqual(result["hub"][0]["status"], "disabled")
        self.assertEqual(result["node"][0]["status"], "disabled")
        for base in (HUB, NODE):
            self.api("GET", base + "version", status=404)
        # Only the concurrent toggle's load() ran; reload itself read via read_snapshot(), never load().
        self.assertEqual(disk_loads, 1)

        # Re-enable, then force continuous fingerprint drift: raises 503 and preserves active pair.
        self.api("POST", BASE + "/toggle", {"enabled": True, "confirm_trust_sha256": sha})
        active_hub = self.hub.extensions
        active_node = self.hub.local.app.extensions
        counter = iter(range(100))
        with patch.object(ExtensionStateStore, "fingerprint", lambda _self: f"drift-{next(counter)}"):
            with self.assertRaises(AdapterError) as ctx:
                reload_registries(self.hub, self.hub.local.app)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (503, "state_lock_timeout"))
        self.assertIs(self.hub.extensions, active_hub)
        self.assertIs(self.hub.local.app.extensions, active_node)
        self.assertFalse(active_node.closed.is_set())
        for base in (HUB, NODE):
            self.assertEqual(self.api("GET", base + "version")["version"], "one")

    def test_toggle_enforces_scan_errors_and_warning_confirmation(self):
        warn_src = "import urllib.request\n" + BACKEND
        ext = fixture(self.managed, "example", target="both", backend=warn_src)
        self.start(embedded=True)
        sha1 = extension_tree_sha256(ext)

        # Invalid accept_warnings type is rejected with 400.
        for bad in ("yes", 1, None, []):
            self.api("POST", BASE + "/toggle", {"enabled": True, "accept_warnings": bad}, 400)

        # Untrusted warned extension requires SHA first, then accept_warnings.
        self.assertEqual(self.api("POST", BASE + "/toggle", {"enabled": True}, 409)["error"],
                         "trust_confirmation_required")
        warn_resp = self.api("POST", BASE + "/toggle", {"enabled": True, "confirm_trust_sha256": sha1}, 409)
        self.assertEqual(warn_resp["error"], "warnings_confirmation_required")
        self.assertIs(warn_resp["needs_trust_confirmation"], True)
        self.assertIs(warn_resp["needs_warning_confirmation"], True)
        self.assertEqual(warn_resp["sha256"], sha1)
        self.assertTrue(any(f["severity"] == "warning" and f["code"] == "network_import" for f in warn_resp["findings"]))

        # Confirming with accept_warnings=True enables and persists warnings_accepted=True.
        self.api("POST", BASE + "/toggle", {"enabled": True, "confirm_trust_sha256": sha1, "accept_warnings": True})
        saved = ExtensionStateStore(self.data).load()["example"]
        self.assertEqual(saved, {"enabled": True, "trusted_sha256": sha1, "warnings_accepted": True})

        # Disabling and re-enabling the exact same SHA keeps warnings_accepted without re-prompting.
        self.api("POST", BASE + "/toggle", {"enabled": False})
        self.api("POST", BASE + "/toggle", {"enabled": True})
        self.assertEqual(self.api("GET", HUB + "version")["version"], "one")

        # Editing the warned extension to a new SHA requires accept_warnings again.
        (ext / "backend.py").write_text(warn_src.replace('"one"', '"two"'), encoding="utf-8")
        sha2 = extension_tree_sha256(ext)
        self.assertEqual(
            self.api("POST", BASE + "/toggle", {"enabled": True, "confirm_trust_sha256": sha2}, 409)["error"],
            "warnings_confirmation_required",
        )
        # Old routes were revoked on drifted failed toggle.
        for base in (HUB, NODE):
            self.api("GET", base + "version", status=404)

        # Legacy entry without warnings_accepted defaults to False and requires accept_warnings.
        store = ExtensionStateStore(self.data)
        write_private(store.path, encode_json({"example": {"enabled": False, "trusted_sha256": sha2}}))
        self.assertEqual(self.api("POST", BASE + "/toggle", {"enabled": True}, 409)["error"],
                         "warnings_confirmation_required")
        self.api("POST", BASE + "/toggle", {"enabled": True, "accept_warnings": True})
        self.assertEqual(self.api("GET", HUB + "version")["version"], "two")

        # Editing to a blocking scan error returns 403 extension_scan_failed with findings and revokes routes.
        (ext / "backend.py").write_text("eval('1')\n" + BACKEND, encoding="utf-8")
        sha3 = extension_tree_sha256(ext)
        err_resp = self.api("POST", BASE + "/toggle",
                            {"enabled": True, "confirm_trust_sha256": sha3, "accept_warnings": True}, 403)
        self.assertEqual(err_resp["error"], "extension_scan_failed")
        self.assertTrue(any(f["severity"] == "error" and f["code"] == "dynamic_exec" for f in err_resp["findings"]))
        for base in (HUB, NODE):
            self.api("GET", base + "version", status=404)

    def test_manage_extension_install_payload_contract(self):
        stub = Mock()
        stub.install_extension.return_value = {"ok": True}
        bad_payloads = (
            {},
            {"id": ""},
            {"id": "local-rag", "version": "0.1.0"},
            {"id": "local-rag", "release_tag": ""},
            {"id": "local-rag", "release_tag": "   "},
            {"id": "local-rag", "release_tag": 123},
            {"id": "local-rag", "expected_version": ""},
            {"id": "local-rag", "expected_version": None},
            {"id": "local-rag", "sha256": ""},
            {"id": "local-rag", "sha256": "xyz"},
            {"id": "local-rag", "sha256": "a" * 63},
            {"id": "local-rag", "trust": "true"},
            {"id": "local-rag", "trust": 1},
            {"id": "local-rag", "accept_warnings": "true"},
            {"id": "local-rag", "accept_warnings": 0},
        )
        for bad in bad_payloads:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                manage_extension(stub, "POST", "/api/extensions/install", bad)
        stub.install_extension.assert_not_called()

        status, _, body = manage_extension(stub, "POST", "/api/extensions/install", {
            "id": "local-rag",
            "release_tag": "v0.6.0",
            "expected_version": "0.1.0",
            "sha256": "A" * 64,
            "trust": False,
            "accept_warnings": True,
        })
        self.assertEqual((status, json.loads(body)), (200, {"ok": True}))
        stub.install_extension.assert_called_once_with(
            "local-rag",
            release_tag="v0.6.0",
            expected_version="0.1.0",
            expected_sha256="A" * 64,
            trust=False,
            accept_warnings=True,
        )

    def test_reload_closes_candidates_on_fingerprint_error_and_swaps_under_lock(self):
        from hyperade_node_agent.extensions import NodeExtensions

        ext = fixture(self.managed, "example", target="both", backend=BACKEND)
        self.start(embedded=True)
        sha = extension_tree_sha256(ext)
        self.api("POST", BASE + "/toggle", {"enabled": True, "confirm_trust_sha256": sha})
        active_hub, active_node = self.hub.extensions, self.hub.local.app.extensions

        def lock_held():
            return bool(any(getattr(hub_extensions._STATE_LOCK_DEPTH, "counts", {}).values()))

        created_nodes = []
        created_hubs = []
        close_lock_states = []
        orig_node_init, orig_hub_init = NodeExtensions.__init__, HubExtensions.__init__
        orig_hub_close = HubExtensions.close

        def spy_node_init(self_reg, *args, **kwargs):
            orig_node_init(self_reg, *args, **kwargs)
            created_nodes.append(self_reg)

        def spy_hub_init(self_reg, *args, **kwargs):
            orig_hub_init(self_reg, *args, **kwargs)
            created_hubs.append(self_reg)

        def spy_hub_close(self_reg):
            close_lock_states.append(lock_held())
            orig_hub_close(self_reg)

        # fingerprint() raising OSError closes both unpublished candidates outside store.lock() and preserves active pair.
        with (patch.object(NodeExtensions, "__init__", spy_node_init),
              patch.object(HubExtensions, "__init__", spy_hub_init),
              patch.object(HubExtensions, "close", spy_hub_close),
              patch.object(ExtensionStateStore, "fingerprint", side_effect=OSError("io fail")),
              self.assertRaises(OSError)):
            reload_registries(self.hub, self.hub.local.app)
        self.assertEqual(len(created_nodes), 1)
        self.assertTrue(created_nodes[0].closed.is_set())
        self.assertFalse(created_hubs[0]._contexts)
        self.assertEqual(close_lock_states, [False])
        self.assertIs(self.hub.extensions, active_hub)
        self.assertIs(self.hub.local.app.extensions, active_node)

        # Normal reload swaps references inside store.lock() and closes old registries outside store.lock().
        close_lock_states.clear()
        orig_lock = ExtensionStateStore.lock
        swapped_while_locked = []
        from contextlib import contextmanager as _cm

        @_cm
        def spy_lock(store_self, timeout=30.0):
            with orig_lock(store_self, timeout=timeout):
                try:
                    yield
                finally:
                    swapped_while_locked.append(self.hub.extensions is not active_hub)

        with (patch.object(ExtensionStateStore, "lock", spy_lock),
              patch.object(HubExtensions, "close", spy_hub_close)):
            reload_registries(self.hub, self.hub.local.app)
        # First lock is read_snapshot (False), second lock is verify+swap (True before lock exits).
        self.assertEqual(swapped_while_locked, [False, True])
        self.assertEqual(close_lock_states, [False])
        self.assertTrue(active_node.closed.is_set())

    def test_state_fingerprint_size_boundary_and_io_errors(self):
        store = ExtensionStateStore(self.data)
        self.assertEqual(store.fingerprint(), "missing")
        raw = b"x" * DEFAULT_MAX_JSON_BYTES
        write_private(store.path, raw)
        self.assertEqual(store.fingerprint(), hashlib.sha256(raw).hexdigest())
        write_private(store.path, raw + b"x")
        invalid = store.fingerprint()
        self.assertTrue(invalid.startswith("invalid:"))
        self.assertEqual(store.fingerprint(), invalid)
        write_private(store.path, raw + b"xx")
        self.assertNotEqual(store.fingerprint(), invalid)
        for error in (PermissionError(), OSError()):
            with (patch.object(hub_extensions, "read_private", side_effect=error),
                  self.assertRaises(type(error)) as raised):
                store.fingerprint()
            self.assertIs(raised.exception, error)

    def test_corrupt_state_disables_extensions_without_overwrite(self):
        ext = fixture(self.root, "example", target="both", backend=BACKEND)
        bare = fixture(self.root, "bare", target="both")
        fixture(self.managed, "managed", target="both")
        path = self.data / "extensions.state.json"
        oversized = b"x" * (DEFAULT_MAX_JSON_BYTES + 1024)
        for raw in (b'{"secret":', b'[]', b'\xff', b'{"example":{"enabled":true}}', oversized):
            with self.subTest(size=len(raw)), self.assertLogs(hub_extensions.__name__, "WARNING") as log:
                write_private(path, raw)
                node = create_local_node(self.data, adapters={})
                with closing(Gateway(data_dir=self.data, ext_dirs=(ext, bare), local_node=node)) as hub:
                    state = hub._extension_state()
                    self.assertEqual(hub.reload_extensions(), state)
                    for rows in state.values():
                        self.assertEqual({r["id"] for r in rows}, {"example", "bare", "managed"})
                        self.assertTrue(all(r["enabled"] is False and r["status"] == "disabled" for r in rows))
                    with self.assertRaises(ExtCliError) as cli_err:
                        list_extensions(self.data)
                    self.assertEqual(cli_err.exception.code, "invalid_state")
                    self.assertNotIn(str(self.data), str(cli_err.exception))
                    with self.assertRaises(ValueError):
                        hub.toggle_extension("example", {"enabled": False})
                warnings = "\n".join(log.output)
                self.assertGreaterEqual(warnings.count("Invalid extensions.state.json"), 2)
                self.assertNotIn(str(self.data), warnings)
                self.assertNotIn("secret", warnings)
                self.assertEqual(path.read_bytes(), raw)

    def test_damaged_record_keeps_valid_pins_but_never_grants_implicit_consent(self):
        clean = fixture(self.managed, "clean", target="both", backend=BACKEND)
        damaged = fixture(self.root, "damaged", target="both", backend=BACKEND)
        unrecorded = fixture(self.root, "unrecorded", target="both")
        store = ExtensionStateStore(self.data)
        raw = encode_json({
            "clean": {"enabled": True, "trusted_sha256": extension_tree_sha256(clean)},
            "damaged": {"enabled": True, "trusted_sha256": extension_tree_sha256(damaged),
                        "privileged_grants": "private-detail"},
        })
        write_private(store.path, raw)
        with self.assertLogs(hub_extensions.__name__, "WARNING") as logs:
            self.start(damaged, unrecorded, embedded=True)
            for rows in self.hub._extension_state().values():
                self.assertEqual({row["id"]: row["status"] for row in rows},
                                 {"clean": "active", "damaged": "disabled", "unrecorded": "disabled"})
            snapshot, fingerprint = store.read_snapshot()
        self.assertNotIn("private-detail", str(logs.output))
        self.assertEqual(fingerprint, hashlib.sha256(raw).hexdigest())
        self.assertEqual(dict(snapshot["damaged"]), {"enabled": False, "trusted_sha256": ""})
        with self.assertRaises(TypeError):
            snapshot["clean"]["enabled"] = False
        with self.assertRaises(ValueError):
            store.toggle("clean", clean, {"enabled": False})
        self.assertEqual(store.path.read_bytes(), raw)

    def test_unreadable_backend_config_does_not_abort_peer_registration(self):
        backend = "def register_hub(ctx):\n    ctx.get_config()\n"
        clean = fixture(self.root, "clean", backend=backend)
        broken = fixture(self.root, "broken", backend=backend)
        large = fixture(self.root, "large", backend=backend)
        store = ExtensionStateStore(self.data)
        config = store._config_paths("broken")[0]
        secret = store._config_paths("large")[1]
        write_private(config, b'{"private-detail":')
        oversized = b"{}".ljust(DEFAULT_MAX_JSON_BYTES + 1)
        write_private(secret, oversized)
        self.start(clean, broken, large)
        rows = {row["id"]: row for row in self.hub.extensions.listing()}
        self.assertEqual(rows["clean"]["status"], "active")
        for name in ("broken", "large"):
            self.assertEqual(rows[name]["error"], "backend_register_failed")
        self.assertNotIn("private-detail", str(rows))
        self.assertEqual(config.read_bytes(), b'{"private-detail":')
        self.assertEqual(secret.read_bytes(), oversized)

    def test_implicit_cli_forbids_unhashable_and_carries_pins_across_initial_retry(self):
        # Unhashable explicit CLI extension (contains .env) must not be implicitly loaded.
        bad_dir = fixture(self.root / "bad-cli", "unhashable", target="both", backend=BACKEND)
        (bad_dir / ".env").write_text("X=1\n", encoding="utf-8")
        with closing(Gateway(data_dir=self.root / "hub-unhash", ext_dirs=(bad_dir,),
                             local_node=create_local_node(self.root / "hub-unhash", adapters={}))) as hub:
            for rows in hub._extension_state().values():
                row, = rows
                self.assertEqual((row["status"], row["enabled"], row["sha256"]), ("untrusted", False, ""))
            self.assertEqual(hub.extensions.dispatch("unhashable", "GET", "version", {}, {}, b"")[0], 404)

        # Initial-load drift retry carries forward attempt-0 pins and refuses modified content.
        cli_ext = fixture(self.root / "retry-cli", "example", target="both", backend=BACKEND)
        data_r = self.root / "hub-retry"
        data_r.mkdir(mode=0o700)
        orig_hub_init = HubExtensions.__init__
        calls = 0

        def drift_and_tamper(self_reg, hub, paths, *, policy):
            nonlocal calls
            calls += 1
            orig_hub_init(self_reg, hub, paths, policy=policy)
            if calls == 1:
                write_private(data_r / "extensions.state.json",
                              encode_json({"other": {"enabled": False, "trusted_sha256": ""}}))
                (cli_ext / "backend.py").write_text(BACKEND.replace('"one"', '"two"'), encoding="utf-8")

        with (patch.object(HubExtensions, "__init__", drift_and_tamper),
              closing(Gateway(data_dir=data_r, ext_dirs=(cli_ext,),
                              local_node=create_local_node(data_r, adapters={}))) as hub):
            self.assertEqual(calls, 2)
            for rows in hub._extension_state().values():
                row, = rows
                self.assertEqual((row["status"], row["enabled"]), ("untrusted", False))
            self.assertEqual(hub.extensions.dispatch("example", "GET", "version", {}, {}, b"")[0], 404)

    def test_reload_blocks_legacy_warned_and_scan_error_without_mutating_state(self):
        # Do not inject the checkout's absolute path into the code under static analysis.
        def marker_source(marker):
            return f'from pathlib import Path\n(Path(__file__).parents[2] / {marker.name!r}).touch()\n'

        warn_marker = self.data / "warn-ran"
        bad_marker = self.data / "bad-ran"
        clean = fixture(self.managed, "clean", target="both", backend=BACKEND)
        warn = fixture(
            self.managed, "warn", target="both",
            backend="import urllib.request\n" + marker_source(warn_marker) + BACKEND,
        )
        bad = fixture(
            self.managed, "bad", target="both",
            backend=marker_source(bad_marker) + 'eval("1")\n' + BACKEND,
        )
        state_bytes = encode_json({
            "clean": {"enabled": True, "trusted_sha256": extension_tree_sha256(clean)},
            "warn": {"enabled": True, "trusted_sha256": extension_tree_sha256(warn)},
            "bad": {"enabled": True, "trusted_sha256": extension_tree_sha256(bad)},
        })
        state_path = self.data / "extensions.state.json"
        write_private(state_path, state_bytes)
        self.start(embedded=True)
        # Read-only reload must not mutate extensions.state.json.
        self.assertEqual(read_private(state_path, max_bytes=4096), state_bytes)
        self.assertFalse(warn_marker.exists())
        self.assertFalse(bad_marker.exists())
        rows = {r["id"]: r for r in self.api("GET", "/api/extensions")}
        self.assertEqual(rows["clean"]["status"], "active")
        self.assertEqual(rows["warn"]["status"], "untrusted")
        self.assertIs(rows["warn"]["needs_warning_confirmation"], True)
        self.assertEqual({f["code"] for f in rows["warn"]["findings"]}, {"network_import"})
        self.assertEqual(rows["bad"]["status"], "untrusted")
        self.assertEqual(rows["bad"]["error"], "extension_scan_failed")
        self.assertEqual({f["code"] for f in rows["bad"]["findings"]}, {"dynamic_exec"})
        self.assertEqual(self.api("GET", "/api/ext/clean/version")["version"], "one")
        self.api("GET", "/api/ext/warn/version", status=404)
        self.api("GET", "/api/nodes/local/ext/warn/version", status=404)
        self.api("GET", "/api/ext/bad/version", status=404)

    def test_request_node_ext_uses_write_scope_for_post_only(self):
        from contextlib import contextmanager as _cm

        fixture(self.root, "example", target="both", backend=BACKEND + """
def register_node(ctx):
    ctx.route("GET", "version", lambda req: {"version": "get"})
    ctx.route("POST", "version", lambda req: {"version": "post"})
""")
        self.start(self.root / "example", embedded=True)
        ctx = self.hub.extensions._contexts["example"]
        scope_calls = []
        active = False
        route_in_scope = []
        orig_scope = self.hub.write_scope
        orig_route = self.hub.route_node

        @_cm
        def spy_scope(**kwargs):
            nonlocal active
            scope_calls.append(kwargs)
            active = True
            try:
                with orig_scope(**kwargs):
                    yield
            finally:
                active = False

        def spy_route(*args, **kwargs):
            route_in_scope.append((args[0], active))
            return orig_route(*args, **kwargs)

        with patch.object(self.hub, "write_scope", spy_scope), patch.object(self.hub, "route_node", spy_route):
            self.assertEqual(ctx.request_node_ext("local", "example", "GET", "version")[0], 200)
            self.assertEqual(ctx.request_node_ext("local", "example", "POST", "version", {"k": 1})[0], 200)
        self.assertEqual(scope_calls, [{"allow_demo": False}])
        self.assertEqual(route_in_scope, [("GET", False), ("POST", True)])
