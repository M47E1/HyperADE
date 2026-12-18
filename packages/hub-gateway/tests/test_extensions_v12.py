import hashlib
import ipaddress
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import Mock, patch

from hyperade_artifact_sandbox.policy import sensitive_segment
from hyperade_hub_gateway.extensions import (
    ExtensionStateStore, extension_tree_sha256, validate_context_response,
)
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode, create_local_node
from hyperade_hub_gateway.server import GatewayServer, Handler
from hyperade_loopback_auth.fs import private_directory, read_private, write_private
from hyperade_protocol import (
    CONFIG_FIELD_TYPES, MAX_CONFIG_FIELDS, MAX_CONTEXT_REQ_BYTES, MAX_CONTEXT_TEXT_BYTES,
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
            (root / "a.txt").write_bytes(b"d")
            expected = hashlib.sha256(b"a.txt\x001\x00" + hashlib.sha256(b"d").digest()
                                      + b"a/b\x003\x00" + hashlib.sha256(b"abc").digest()).hexdigest()
            self.assertEqual(extension_tree_sha256(root), expected)
            (root / "x.pyc").touch()
            (root / "__pycache__").mkdir()
            (root / "__pycache__" / "other").touch()
            self.assertEqual(extension_tree_sha256(root), expected)
            with directory_link(root / "link", root / "a"), self.assertRaises(OSError):
                extension_tree_sha256(root)
            os.link(root / "a.txt", Path(tmp) / "hardlink")
            with self.assertRaises(OSError):
                extension_tree_sha256(root)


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
        self.assertEqual(json.loads(read_private(public, max_bytes=2048)), {k: v for k, v in values.items() if k != "key"})
        self.assertEqual(json.loads(read_private(private, max_bytes=2048)), {"key": "fixture-value"})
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
        self.assertEqual(json.loads(read_private(private, max_bytes=2048)), {})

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
                         {"example": {"enabled": True, "trusted_sha256": original}})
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
            self.assertEqual((row["status"], row["trusted"], row["sha256"], row["needs_trust_confirmation"]),
                             ("untrusted", False, current, True))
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
        ext = fixture(self.root, "example", target="both", backend=BACKEND)
        self.start(ext, embedded=True)
        modules = {base: self.api("GET", base + "version")["module"] for base in (HUB, NODE)}
        old = self.hub.local.app.extensions
        since = self.hub.log.cursor()
        backend = ext / "backend.py"
        stamp = backend.stat()
        backend.write_text(BACKEND.replace('"one"', '"two"'), encoding="utf-8")
        os.utime(backend, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.api("POST", RELOAD)
        self.assertTrue(old.closed.is_set())
        self.assertTrue((self.data / "ext" / "example" / "hub-closed").exists())
        self.assertTrue((self.hub.local.app.data_dir / "ext" / "example" / "node-closed").exists())
        for base in (HUB, NODE):
            result = self.api("GET", base + "version")
            self.assertNotEqual(modules[base], result["module"])
            self.assertEqual(result["version"], "two")
        event, = read_events(self.server.server_port, f"/api/events?since={since}", 1)
        self.assertEqual((event["type"], event["payload"]), ("extensions.updated", {}))
        # The first toggle is explicit consent even for legacy CLI modules.
        prompt = self.api("POST", BASE + "/toggle", {"enabled": True}, 409)
        self.api("POST", BASE + "/toggle", {"enabled": True, "confirm_trust_sha256": prompt["sha256"]})
        backend.write_text(BACKEND, encoding="utf-8")
        self.api("POST", BASE + "/toggle", {"enabled": True}, 409)
        for base in (HUB, NODE):
            self.api("GET", base + "version", status=404)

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
        self.assertEqual([row["id"] for row in self.api("GET", "/api/extensions")], ["external"])

    def test_context_bounds_shape_redaction_and_other_routes(self):
        ext = fixture(self.root, "example", context_provider=PROVIDER, backend="""
def register_hub(ctx):
    def context(req):
        if req.body == b"bad":
            return {"items": [{"title": 42}]}
        return {"items": [{"title": "T", "source": "S", "snippet": "é" * 16383},
                          {"title": "", "source": "", "snippet": "!" if req.body == b"over" else ""}]}
    ctx.route("POST", "context", context)
    ctx.route("POST", "raw", lambda req: {"size": len(req.body)})
""")
        self.start(ext)
        path = HUB + "context"
        body = b"x" * MAX_CONTEXT_REQ_BYTES
        self.assertEqual(len(self.api("POST", path, body)["items"][0]["snippet"]), 16383)
        self.api("POST", path, body + b"!", 413)
        self.assertEqual(self.api("POST", HUB + "raw", body + b"!"), {"size": len(body) + 1})
        for payload in (b"bad", b"over"):
            self.assertEqual(self.api("POST", path, payload, 502), {"error": "invalid_context_response"})
        item = {"title": "T", "source": "S", "snippet": "Bearer fixture"}
        for bad in ([], {}, {"items": {}}, {"items": [None]}, {"items": [dict(item, extra="x")]},
                    {"items": [dict(item, source=42)]}, {"items": [], "extra": "x"}):
            self.assertEqual(validate_context_response(200, {}, encode_json(bad))[0], 502)
        status, _, raw = validate_context_response(200, {}, encode_json({"items": [item]}))
        self.assertEqual(status, 200)
        self.assertNotIn(b"fixture", raw)

    def test_management_routes_are_local_owner_only_and_disabled_in_demo(self):
        self.start()
        routes = (("GET", BASE + "/config"), ("POST", BASE + "/config"), ("POST", RELOAD),
                  ("POST", BASE + "/toggle"), ("DELETE", BASE))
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
