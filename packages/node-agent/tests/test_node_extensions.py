import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

from hyperade_node_agent import NodeApp
from hyperade_protocol import decode_json, encode_json


def fixture(root, name, source=None, *, ext_id=None):
    folder = root / name
    folder.mkdir(parents=True)
    manifest = {"schema": 1, "id": ext_id or name, "name": name, "version": "1", "target": "node",
                "backend": "backend.py"}
    (folder / "extension.json").write_bytes(encode_json(manifest))
    if source is not None:
        (folder / "backend.py").write_text(source, encoding="utf-8")
    return folder


class NodeExtensionsTest(unittest.TestCase):
    def test_unset_never_loads_or_creates_extension_directory(self):
        with TemporaryDirectory() as tmp, patch("hyperade_node_agent.app.NodeExtensions") as load:
            with patch.dict(os.environ, HYPERADE_EXT_DIRS="ignored-by-programmatic-api"):
                app = NodeApp(data_dir=tmp, adapters={}, drop_enabled=False)
            try:
                self.assertEqual(app.health()["extensions"], {})
                self.assertFalse((Path(tmp) / "ext").exists())
                load.assert_not_called()
            finally:
                app.close()

    def test_get_config_is_scoped_fresh_and_never_persisted_or_published(self):
        with TemporaryDirectory() as tmp:
            root, state = Path(tmp) / "plugins", Path(tmp) / "node"
            source = """
def register_node(ctx):
    def read(req):
        copy = ctx.get_config()
        if copy:
            copy["settings"]["names"].append("changed")
            copy["other"] = True
        return ctx.get_config()
    ctx.route("GET", "read", read)
"""
            for name in ("one", "two"):
                folder = fixture(root, "plugin-" + name, source, ext_id=name)
                (folder / "config.json").write_bytes(b'{"wrong":"source"}')
            app = NodeApp(data_dir=state, adapters={}, drop_enabled=False, ext_dirs=(root,))
            try:
                def read(name):
                    status, _, raw = app.request("GET", f"/node/v1/ext/{name}/read", {}, None)
                    self.assertEqual(status, 200)
                    return decode_json(raw)

                path = state / "ext" / "one" / "config.json"
                self.assertEqual(read("one"), {})
                self.assertFalse(path.exists())
                for value in ("private-one", "updated-one"):
                    config = dict(settings=dict(names=[value], enabled=False, count=0))
                    saved = encode_json(config)
                    path.write_bytes(saved)
                    self.assertEqual(read("one"), config)
                    self.assertEqual(read("two"), {})
                    self.assertEqual(path.read_bytes(), saved)
                    self.assertNotIn(value, repr((app.extensions.listing(), app.health())))
            finally:
                app.close()

    def test_get_config_rejects_malformed_oversized_and_linked_files(self):
        with TemporaryDirectory() as tmp:
            root, state = Path(tmp) / "plugins", Path(tmp) / "node"
            fixture(root, "fixture", 'def register_node(ctx): ctx.route("GET", "read", lambda req: ctx.get_config())')
            app = NodeApp(data_dir=state, adapters={}, drop_enabled=False, ext_dirs=(root,))
            try:
                path = state / "ext" / "fixture" / "config.json"

                def check():
                    status, _, raw = app.request("GET", "/node/v1/ext/fixture/read", {}, None)
                    self.assertEqual((status, decode_json(raw)), (200, {}))

                for raw in (b"[]", b"null", b"{", b"\xff", b'{"key":"' + b"x" * (64 << 10) + b'"}'):
                    path.write_bytes(raw)
                    check()
                path.unlink()
                outside = state / "other.json"
                outside.write_bytes(b'{"wrong":"outside"}')
                os.link(outside, path)
                check()
                if os.name == "posix":
                    path.unlink()
                    path.symlink_to(outside)
                    check()
            finally:
                app.close()

    def test_isolated_loading_routes_telemetry_and_close(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "plugins"
            fixture(root, "a-shared", "def register_node(ctx): pass")
            fixture(root, "b-register", """
def register_node(ctx):
    ctx.route("GET", "failed", lambda req: {"bad": True})
    ctx.register_telemetry(lambda: {"bad": True})
    raise RuntimeError("private failure")
""", ext_id="retry-id")
            fixture(root, "c-active", """
def register_node(ctx):
    def slow():
        import time
        (ctx.data_dir / "started").touch()
        while not (ctx.data_dir / "release").exists():
            time.sleep(.01)
        return {"ok": {"value": 1}}
    def broken(req):
        raise RuntimeError("private failure")
    def shutdown():
        raise RuntimeError("private failure")
    ctx.register_telemetry(slow)
    ctx.on_close(lambda: (ctx.data_dir / "closed").touch())
    ctx.on_close(shutdown)
    ctx.route("GET", "tree/*", lambda method, subpath, query, headers, body: [method, subpath, query])
    ctx.route("GET", "tree/exact", lambda req: (202, {"exact": True}))
    ctx.route("GET", "broken", broken)
""", ext_id="retry-id")
            fixture(root, "d-duplicate", "raise RuntimeError('must not execute')", ext_id="retry-id")
            fixture(root, "e-oversized", """
def register_node(ctx):
    ctx.register_telemetry(lambda: {"value": "x" * (16 << 10)})
""")
            fixture(root, "f-collector", """
def collect():
    raise RuntimeError("private failure")
def register_node(ctx):
    ctx.register_telemetry(collect)
    ctx.on_close(lambda: (ctx.data_dir / "closed").touch())
""")
            source = root / "a-shared" / "backend.py"
            hardlink = fixture(root, "g-hardlink") / "backend.py"
            os.link(source, hardlink)
            fixture(root, "h-import-fail", "raise SystemExit('private failure')")
            fixture(root, "i-deep", """
def register_node(ctx):
    value = []
    for _ in range(550):
        value = [value]
    ctx.register_telemetry(lambda: {"value": value})
""")
            state = Path(tmp) / "node"
            app = NodeApp(data_dir=state, adapters={}, drop_enabled=False, ext_dirs=(root,))
            data = state / "ext" / "retry-id"
            try:
                deadline = monotonic() + 3
                while not (data / "started").exists() and monotonic() < deadline:
                    sleep(.01)
                self.assertTrue((data / "started").exists())
                self.assertNotIn("retry-id", app.health()["extensions"])
                (data / "release").touch()
                deadline = monotonic() + 3
                while True:
                    latest = app.health()["extensions"]
                    if len(latest) == 4 or monotonic() >= deadline:
                        break
                    sleep(.01)
                self.assertEqual(latest, {"retry-id": {"ok": {"value": 1}},
                                         "e-oversized": {"_error": "telemetry_oversized"},
                                         "f-collector": {"_error": "telemetry_failed"},
                                         "i-deep": {"_error": "telemetry_failed"}})
                latest["retry-id"]["ok"]["value"] = 2
                self.assertEqual(app.health()["extensions"]["retry-id"], {"ok": {"value": 1}})
                base = "/node/v1/ext/retry-id/"
                for path, status, result in (
                    ("tree/one/two?x=3", 200, ["GET", "tree/one/two", {"x": "3"}]),
                    ("tree/exact", 202, {"exact": True}), ("tree", 404, {"error": "not_found"}),
                    ("failed", 404, {"error": "not_found"}), ("broken", 500, {"error": "extension_error"}),
                ):
                    got, _, raw = app.request("GET", base + path, {}, None)
                    self.assertEqual((got, decode_json(raw)), (status, result))
                rows = app.extensions.listing()
                self.assertEqual([row.get("error") for row in rows],
                                 ["backend_import_failed", "backend_register_failed", None, "duplicate_id",
                                  None, None, "backend_import_failed", "backend_import_failed", None])
                self.assertNotIn("private failure", str(rows))
            finally:
                (data / "release").touch(exist_ok=True)
                app.close()
            self.assertTrue((data / "closed").exists())
            self.assertTrue((state / "ext" / "f-collector" / "closed").exists())
