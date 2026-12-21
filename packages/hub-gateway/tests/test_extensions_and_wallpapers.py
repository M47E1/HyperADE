import gzip
import json
import os
import tempfile
import unittest
from contextlib import closing, nullcontext
from email.message import Message
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from time import monotonic, sleep
from unittest.mock import Mock, patch

from test_hub_gateway import PNG, TOKEN, directory_link, request, running

from hyperade_artifact_sandbox import SVG_CSP
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.remote import PREFIX, RemoteNode
from hyperade_hub_gateway.server import GatewayServer, Handler
from hyperade_hub_gateway.theme import DEFAULT_THEME, ThemeStore
from hyperade_node_agent import NodeApp, NodeServer
from hyperade_mesh_auth import format_public_key

SAMPLE = Path(__file__).resolve().parents[3] / "examples/sample-extension"


def fixture(root, name, *, backend=None, **values):
    directory = root / name
    directory.mkdir(parents=True)
    manifest = {"schema": 1, "id": name, "name": name, "version": "1", "target": "hub"} | values
    if backend is not None:
        manifest["backend"] = "backend.py"
        (directory / "backend.py").write_text(backend, encoding="utf-8")
    (directory / "extension.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory


class HubExtensionsTest(unittest.TestCase):
    def test_denied_post_drains_small_body_before_reply_except_413(self):
        body = b"x" * 16384
        for status, consumed in ((403, len(body)), (413, 0)):
            handler = Handler.__new__(Handler)
            handler.command = "POST"
            handler.headers = Message()
            handler.headers["Content-Length"] = str(len(body))
            handler.rfile = BytesIO(body)
            handler._send = Mock(side_effect=lambda _: self.assertEqual(handler.rfile.tell(), consumed))
            handler._deny(status, "forbidden" if status == 403 else "payload_too_large")
            handler._send.assert_called_once()

    def test_default_no_scan_no_node_dependency_and_no_public_extensions(self):
        with (tempfile.TemporaryDirectory() as tmp,
              patch("hyperade_hub_gateway.local.import_module", side_effect=ModuleNotFoundError(
                  name="hyperade_node_agent")),
              patch("hyperade_hub_gateway.extensions.ExtensionRegistry.load") as load):
            hub = Gateway(data_dir=tmp)
            with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server:
                port = server.server_port
                for path in ("/api/extensions", "/api/ext/sample/ping", "/api/ext-assets/sample/ui/index.js",
                             "/api/nodes/local/ext/sample/info"):
                    self.assertEqual(request(port, "GET", path, auth=False)[0], 401)
                self.assertEqual(json.loads(request(port, "GET", "/api/extensions")[2]), [])
                self.assertEqual(hub.state()["nodes"][0]["extensions"], {})
                hub.toggle_demo(True)
                self.assertTrue(all(row["extensions"] == {} for row in hub.state()["nodes"]))
                self.assertFalse((Path(tmp) / "ext").exists())
                load.assert_not_called()

    def test_sample_embedded_and_paired_remote_end_to_end(self):
        loopback = ("127.0.0.0/8",)
        helpers = """
def check_headers(headers):
    return {"lookup": headers["X-Sample"], "get": headers.get("x-sample"),
            "present": "X-sAMPLE" in headers, "iterated": dict(headers.items()).get("x-sample")}
def register_hub(ctx):
    ctx.route("GET", "relay/*", lambda req: ctx.request_node_ext(
        req.subpath.split("/")[1], "hello-warroom", "GET", "info"))
    ctx.route("GET", "headers", lambda req: check_headers(req.headers))
    ctx.route("GET", "relay-headers/*", lambda req: ctx.request_node_ext(
        req.subpath.split("/")[1], "sample-relay", "GET", "headers", headers={"x-sample": req.headers["X-Sample"]}))
def register_node(ctx):
    ctx.route("GET", "headers", lambda method, subpath, query, headers, body: check_headers(headers))
    ctx.route("POST", "raw", lambda req: (202, {"Content-Type": "application/octet-stream",
        "X-Sample": "response", "Set-Cookie": "blocked=1"}, req.body + b":" + req.headers["X-Sample"].encode()))
    value = []
    for _ in range(550):
        value = [value]
    ctx.register_telemetry(lambda: {"value": value})
"""
        with (tempfile.TemporaryDirectory() as tmp,
              patch("hyperade_hub_gateway.remote.TAILNET", loopback),
              patch("hyperade_hub_gateway.gateway.TAILNET", loopback)):
            root = Path(tmp)
            relay = fixture(root, "sample-relay", target="both", backend=helpers)
            app = NodeApp("desk", data_dir=root / "desk", adapters={}, drop_enabled=False,
                          allowed_cidrs=loopback, ext_dirs=(SAMPLE, relay))
            with running(NodeServer(app, port=0)) as node_server:
                hub = Gateway(data_dir=root / "hub", ext_dirs=(SAMPLE, relay),
                              discover=lambda _: {"self": {"tailscale_ip": "100.64.0.1"}, "peers": []})
                with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server:
                    port = server.server_port
                    manifest, extra = json.loads(request(port, "GET", "/api/extensions")[2])
                    self.assertEqual((manifest["id"], manifest["status"], extra["id"]),
                                     ("hello-warroom", "active", "sample-relay"))
                    ui = manifest["ui"]
                    self.assertEqual(len(ui["slots"]), 4)
                    self.assertEqual(ui["style"], "/api/ext-assets/hello-warroom/ui/style.css")
                    self.assertEqual(ui["entry"], "/api/ext-assets/hello-warroom/ui/index.js")
                    status, headers, data = request(port, "GET", ui["entry"])
                    self.assertEqual((status, headers["Content-Type"], headers["X-Content-Type-Options"],
                                      headers["Cache-Control"]), (200, "text/javascript; charset=utf-8", "nosniff", "no-cache"))
                    self.assertIn(b"export function mount", data)
                    svg = request(port, "GET", "/api/ext-assets/hello-warroom/ui/status.svg")
                    self.assertEqual((svg[0], svg[1]["Content-Security-Policy"]), (200, SVG_CSP))
                    ping = "/api/ext/hello-warroom/ping"
                    echo = "/api/ext/hello-warroom/echo"
                    self.assertEqual(json.loads(request(port, "GET", ping)[2])["ok"], True)
                    self.assertEqual(json.loads(request(port, "POST", echo, {"echo": [1, 2]})[2]), {"echo": [1, 2]})
                    self.assertEqual(request(port, "POST", echo, auth=False)[0], 401)
                    self.assertEqual(request(port, "POST", echo, headers={"Content-Length": "1048577"})[0], 413)
                    peer = {"tailscale_ip": "127.0.0.1", "port": node_server.server_port,
                            "code": app.issue_pairing_code().code}
                    self.assertEqual(request(port, "POST", "/api/mesh/pair", peer)[0], 201)
                    for node_id in ("local", "desk"):
                        for path in (f"/api/nodes/{node_id}/ext/hello-warroom/info",
                                     f"/api/ext/sample-relay/relay/{node_id}"):
                            status, _, raw = request(port, "GET", path)
                            self.assertEqual((status, json.loads(raw)["node_id"]), (200, node_id))
                    expected = {"lookup": "request", "get": "request", "present": True, "iterated": "request"}
                    for path in ("/api/ext/sample-relay/headers", "/api/nodes/local/ext/sample-relay/headers",
                                 "/api/nodes/desk/ext/sample-relay/headers", "/api/ext/sample-relay/relay-headers/local",
                                 "/api/ext/sample-relay/relay-headers/desk"):
                        with self.subTest(path=path):
                            status, _, raw = request(port, "GET", path, headers={"x-sample": "request"})
                            self.assertEqual((status, json.loads(raw)), (200, expected))
                    path = "/api/nodes/desk/ext/sample-relay/raw"
                    status, headers, raw = request(port, "POST", path, b"data", {"X-Sample": "request"})
                    self.assertEqual((status, headers["X-Sample"], raw), (202, "response", b"data:request"))
                    self.assertIsNone(headers["Set-Cookie"])
                    self.assertEqual(request(port, "POST", path, headers={"Content-Length": "1048577"})[0], 413)
                    client = hub.remote["desk"]
                    deadline = monotonic() + 4
                    while True:
                        client.refresh_adapters()
                        state = json.loads(request(port, "GET", "/api/mesh/state")[2])
                        extensions = {row["id"]: row["extensions"] for row in state["nodes"]}
                        if all(len(val) == 2 for val in extensions.values()) or monotonic() >= deadline:
                            break
                        sleep(.01)
                    self.assertEqual({key: val["hello-warroom"]["status"] for key, val in extensions.items()},
                                     {"local": "sample", "desk": "sample"})
                    for rows in extensions.values():
                        self.assertEqual(rows["sample-relay"], {"_error": "telemetry_failed"})
                    public = json.loads(request(node_server.server_port, "GET", PREFIX + "/health", auth=False)[2])
                    self.assertNotIn("extensions", public)
                    self.assertNotIn("adapters", public)
                    self.assertFalse(client.drop_enabled)
                    self.assertFalse(next(row["drop_enabled"] for row in state["nodes"] if row["id"] == "desk"))
                    raw_health = json.loads(client.request("GET", PREFIX + "/status", {}, None)[2])
                    self.assertEqual(raw_health["extensions"]["sample-relay"], {"_error": "telemetry_failed"})
                    value = []
                    for _ in range(550):
                        value = [value]
                    raw_health["extensions"].update({"invalid/id": {}, "oversized": {"v": "x" * 16384},
                                                     "wrong-type": [], "deep": {"v": value}})
                    with patch.object(app, "health", return_value=raw_health):
                        client.refresh_adapters()
                    self.assertEqual(set(client.extensions), {"hello-warroom", "sample-relay"})
                    status, _, raw = request(port, "GET", "/api/mesh/state")
                    desk = next(row for row in json.loads(raw)["nodes"] if row["id"] == "desk")
                    self.assertEqual((status, desk["extensions"]), (200, client.extensions))

    def test_extension_assets_negotiate_gzip_after_authentication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ext = fixture(root, "compress", ui={"entry": "ui/index.js", "slots": [{"kind": "nav_tab"}]})
            (ext / "ui").mkdir()
            files = {"index.js": b"void 0;\n" * 200, "style.css": b"p{}" * 400, "data.json": b"[0]" + b" " * 800}
            for name, data in files.items():
                (ext / "ui" / name).write_bytes(data)
            hub = Gateway(data_dir=root / "hub", local_node=UnavailableNode(), ext_dirs=(ext,))
            with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server:
                for name, data in files.items():
                    path = "/api/ext-assets/compress/ui/" + name
                    accept = {"Accept-Encoding": "br, gzip;q=0.8"}
                    self.assertEqual(request(server.server_port, "GET", path, auth=False, headers=accept)[0], 401)
                    status, headers, body = request(server.server_port, "GET", path, headers=accept)
                    self.assertEqual((status, headers["Vary"], headers["Content-Encoding"]), (200, "Accept-Encoding", "gzip"))
                    self.assertLess(len(body), len(data))
                    self.assertEqual(gzip.decompress(body), data)
                    status, headers, body = request(server.server_port, "GET", path, headers={"Accept-Encoding": "*, gzip;q=0"})
                    self.assertEqual((status, headers["Vary"], headers["Content-Encoding"], body),
                                     (200, "Accept-Encoding", None, data))

    def test_asset_denials_and_failed_extension_isolation(self):
        ui = {"entry": "ui/index.js", "slots": [{"kind": "nav_tab"}]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture(root, "a-crash", backend="raise RuntimeError('private detail')")
            fixture(root, "b-bad", backend="""
def register_hub(ctx):
    ctx.route("GET", "partial", lambda req: {"bad": True})
    raise RuntimeError("private detail")
""")
            bad_json = fixture(root, "c-json")
            (bad_json / "extension.json").write_text("{", encoding="utf-8")
            ui_only = fixture(root, "d-ui", target="node", ui=ui)
            assets = ui_only / "ui"
            assets.mkdir()
            (assets / "index.js").write_text("export {};", encoding="utf-8")
            outside = root / "outside"
            outside.mkdir()
            (outside / "leak.js").write_text("no access", encoding="utf-8")
            (outside / "index.js").write_text("no access", encoding="utf-8")
            bad_ui = fixture(root, "e-linked-ui", ui=ui)
            clean = fixture(root, "f-active", backend="""
def register_hub(ctx):
    def fail(req):
        raise RuntimeError("private detail")
    def bad_close():
        raise RuntimeError("private detail")
    ctx.route("GET", "fail", fail)
    ctx.on_close(lambda: (ctx.data_dir / "closed").touch())
    ctx.on_close(bad_close)
""")
            fixture(root, "g-dup", id="f-active")
            alias = root / "linked-root"
            with (directory_link(bad_ui / "ui", outside), directory_link(alias, ui_only)):
                hub = Gateway(data_dir=root / "hub", local_node=UnavailableNode(), ext_dirs=(root, root / "missing", alias))
                for name in (".hidden.json", "nodes.json", "plain.txt"):
                    (assets / name).write_text("no access", encoding="utf-8")
                with (assets / "large.png").open("wb") as stream:
                    stream.truncate((4 << 20) + 1)
                os.link(outside / "leak.js", assets / "linked.js")
                with directory_link(assets / "escape", outside), running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server:
                    port = server.server_port
                    rows = json.loads(request(port, "GET", "/api/extensions")[2])
                    self.assertEqual([row.get("error") for row in rows], [
                        "backend_import_failed", "backend_register_failed", "invalid_manifest", None,
                        None, None, "duplicate_id", "unsafe_directory", "unsafe_directory"])
                    by_id = {row.get("id"): row for row in rows if row.get("id")}
                    self.assertEqual(by_id["e-linked-ui"]["status"], "untrusted")
                    self.assertEqual(request(port, "GET", "/api/ext-assets/e-linked-ui/ui/index.js")[0], 404)
                    self.assertNotIn(str(root), str(rows))
                    self.assertNotIn("private detail", str(rows))
                    self.assertEqual(request(port, "GET", "/api/ext/b-bad/partial")[0], 404)
                    status, _, raw = request(port, "GET", "/api/ext/f-active/fail")
                    self.assertEqual((status, json.loads(raw)), (500, {"error": "extension_error"}))
                    base = "/api/ext-assets/d-ui/ui/"
                    self.assertEqual(request(port, "GET", base + "index.js")[0], 200)
                    for f in ("escape/leak.js", ".hidden.json", "nodes.json", "plain.txt", "large.png", "linked.js"):
                        self.assertEqual(request(port, "GET", base + f)[0], 404, f)
                    for path in (base + "../backend.py", base + "%2e%2e/backend.py", base + "escape%2fleak.js",
                                 "/api/ext/f-active/%2e%2e/fail", "/api/nodes/local/ext/f-active/%2e%2e/fail"):
                        self.assertEqual(request(port, "GET", path)[0], 400, path)
            self.assertTrue((hub.data / "ext" / clean.name / "closed").is_file())

    def test_demo_hides_manifest_and_rejects_extensions_before_dispatch(self):
        drained = []

        class RecordingHandler(Handler):
            def _drain_reject(self, *args, **kwargs):
                stream = self.rfile

                def read(size):
                    data = stream.read(size)
                    drained.append((self.path, data))
                    return data

                with patch.object(self, "rfile", SimpleNamespace(read=read)):
                    super()._drain_reject(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            hub = Gateway(data_dir=tmp, local_node=UnavailableNode(), ext_dirs=(SAMPLE,))
            with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server:
                port = server.server_port
                listing = "/api/extensions"
                hub_ext = "/api/ext/hello-warroom/"
                node_ext = "/api/nodes/local/ext/hello-warroom/info"
                remote_ext = "/api/nodes/desk/ext/hello-warroom/info"
                assets = "/api/ext-assets/hello-warroom/ui/index.js"
                self.assertEqual(json.loads(request(port, "GET", listing)[2])[0]["status"], "active")
                self.assertEqual(request(port, "GET", hub_ext + "ping")[0], 200)
                hub.toggle_demo(True)
                status, _, raw = request(port, "GET", listing)
                self.assertEqual((status, json.loads(raw)), (200, []))
                self.assertEqual(request(port, "GET", hub_ext + "ping", auth=False)[0], 401)
                with (patch.object(server, "RequestHandlerClass", RecordingHandler),
                      patch.object(hub.extensions, "dispatch") as dispatch,
                      patch.object(hub.local, "request") as local_request):
                    gets = (hub_ext + "ping", node_ext, remote_ext, assets)
                    posts = (hub_ext + "echo", node_ext, remote_ext) * 3
                    payload = {"echo": 1}
                    expected = (409, {"error": "extensions_disabled_in_demo"})
                    for method, paths, body in (("GET", gets, None), ("POST", posts, payload)):
                        for path in paths:
                            with self.subTest(method=method, path=path):
                                status, _, raw = request(port, method, path, body)
                                self.assertEqual((status, json.loads(raw)), expected)
                    self.assertEqual(drained, [(path, json.dumps(payload).encode()) for path in posts])
                    dispatch.assert_not_called()
                    local_request.assert_not_called()
                hub.toggle_demo(False)
                self.assertEqual(request(port, "GET", hub_ext + "ping")[0], 200)

    def test_mesh_online_follows_remote_stream_not_cached_adapters(self):
        with (tempfile.TemporaryDirectory() as tmp,
              closing(Gateway(data_dir=tmp, local_node=UnavailableNode())) as hub):
            peer = {"id": "desk", "name": "Desk", "tailscale_ip": "100.64.0.4", "port": 18090,
                    "public_key": format_public_key(hub.public), "adapters": ["codex"], "drop_enabled": True}
            remote = RemoteNode(peer, hub.local_id, hub.seed)
            hub.registry["nodes"].append(peer)
            hub.remote["desk"] = remote
            remote.adapters = {"codex": {"id": "codex", "online": True}}
            headers = Message()
            headers["Content-Type"] = "text/event-stream"
            beat = {"seq": 1, "ts": "2026-12-01T00:00:00Z", "node_id": "desk", "adapter_id": "codex",
                    "type": "heartbeat", "payload": {}}
            frame = b"data: " + json.dumps(beat).encode() + b"\n"
            def report():
                return {row["id"]: row["online"] for row in hub.state()["nodes"]}
            self.assertEqual(report(), {"local": False, "desk": False})
            with patch.object(remote, "schedule_adapters"):
                for end in (b"", OSError("connection lost"), "close-generator", "close-client"):
                    with self.subTest(end=end):
                        terminal = end if isinstance(end, (bytes, OSError)) else b""
                        response = SimpleNamespace(status=200, headers=headers,
                                                   readline=Mock(side_effect=[frame, b"\n", terminal]))
                        with patch.object(remote, "_signed", return_value=nullcontext(response)):
                            events = remote.events(None)
                            self.assertEqual(next(events), beat)
                            self.assertEqual(report(), {"local": False, "desk": True})
                            if end == "close-client":
                                remote.close()
                                self.assertFalse(report()["desk"])
                                events.close()
                            elif end == "close-generator":
                                events.close()
                            elif isinstance(end, OSError):
                                with self.assertRaises(OSError):
                                    next(events)
                            else:
                                with self.assertRaises(StopIteration):
                                    next(events)
                            self.assertFalse(report()["desk"])
                            self.assertTrue(remote.adapters["codex"]["online"])
            hub.toggle_demo(True)
            self.assertTrue(all(report().values()))


class WallpaperTest(unittest.TestCase):
    def test_migrate_all_legacy_presets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for old, new in (("obsidian", "dark"), ("slate", "geek"), ("daylight", "light")):
                with self.subTest(old=old):
                    (root / "config.json").write_text(json.dumps({"preset": old, "sprite_enabled": False}),
                                                      encoding="utf-8")
                    theme = ThemeStore(root).preferences()
                    self.assertEqual(theme["preset"], new)
                    self.assertIs(theme["sprite_enabled"], False)

    def test_post_normalizes_legacy_presets_and_persists_only_canonical_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Gateway(data_dir=tmp, demo=True)
            with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server:
                port = server.server_port
                for old, new in (("obsidian", "dark"), ("slate", "geek"), ("daylight", "light")):
                    with self.subTest(old=old):
                        status, _, raw = request(port, "POST", "/api/theme", {"preset": old})
                        self.assertEqual((status, json.loads(raw)["preset"]), (200, new))
                        self.assertEqual(json.loads((hub.theme / "config.json").read_bytes())["preset"], new)
                        self.assertEqual(ThemeStore(hub.theme).preferences()["preset"], new)
                for invalid in ("obsolete", "Dark", False, ["slate"]):
                    self.assertEqual(request(port, "POST", "/api/theme", {"preset": invalid})[0], 400)
                self.assertEqual(ThemeStore(hub.theme).preferences()["preset"], "light")

    def test_legacy_default_nulls_still_get_manual_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.joinpath("config.json").write_text(json.dumps({
                "wallpaper_url": None, "wallpapers": {"dark": None, "light": "/theme-custom/explicit.png",
                                                     "geek": None}}), encoding="utf-8")
            for name in ("wallpaper.png", "wallpaper-dark.png", "wallpaper-light.png", "explicit.png"):
                root.joinpath(name).write_bytes(PNG)
            first = ThemeStore(root).preferences({"sprite_mood": "focus"})
            self.assertEqual(first["wallpaper_url"], "/theme-custom/wallpaper.png")
            self.assertEqual(first["wallpapers"]["dark"], "/theme-custom/wallpaper-dark.png")
            self.assertEqual(first["wallpapers"]["light"], "/theme-custom/explicit.png")
            self.assertEqual(ThemeStore(root).preferences(), first)

    def test_upload_merge_clear_and_manual_fallback_without_cached_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Gateway(data_dir=tmp, demo=True)
            for name in ("wallpaper-geek.png", "wallpaper-dark.png", "wallpaper.png", "node-local.png"):
                (hub.theme / name).write_bytes(PNG)
            with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server:
                port, endpoint = server.server_port, "/api/theme"
                theme = json.loads(request(port, "GET", endpoint)[2])
                self.assertEqual((theme["preset"], theme["sprite_enabled"]), ("dark", True))
                self.assertEqual(theme["wallpapers"], {"dark": "/theme-custom/wallpaper-dark.png",
                                                       "light": None, "geek": "/theme-custom/wallpaper-geek.png"})
                self.assertEqual(theme["wallpaper_url"], "/theme-custom/wallpaper.png")
                self.assertEqual(theme["node_icons"], {"local": "/theme-custom/node-local.png"})
                self.assertEqual(theme["files"], sorted(theme["files"]))
                with patch.object(hub.theme_store, "_inventory", side_effect=AssertionError("cached GET scanned")):
                    self.assertEqual(json.loads(request(port, "GET", endpoint)[2]), theme)
                headers = {"X-HyperADE-Filename": "wall.png", "Content-Type": "image/png"}
                uploaded = {}
                for preset in ("dark", "light", "geek"):
                    status, _, raw = request(port, "POST", endpoint + "/upload", PNG,
                                             headers | {"X-HyperADE-Theme-Kind": "wallpaper_" + preset})
                    self.assertEqual(status, 201)
                    uploaded[preset] = json.loads(raw)["url"]
                status, _, raw = request(port, "POST", endpoint + "/upload", PNG, headers | {
                    "X-HyperADE-Theme-Kind": "wallpaper", "X-HyperADE-Theme-Preset": "light"})
                self.assertEqual(status, 201)
                uploaded["light"] = json.loads(raw)["url"]
                self.assertEqual(json.loads(raw)["theme"]["wallpapers"], uploaded)
                status, _, raw = request(port, "POST", endpoint,
                                         {"wallpapers": {"dark": None, "light": None}, "wallpaper_url": None})
                self.assertEqual(status, 200)
                cleared = json.loads(raw)
                self.assertEqual(cleared.keys(), DEFAULT_THEME.keys() | {"files"})
                self.assertIsNone(cleared["wallpaper_url"])
                self.assertEqual(cleared["wallpapers"], {"dark": None, "light": None, "geek": uploaded["geek"]})
                self.assertIsNone(json.loads((hub.theme / "config.json").read_bytes())["wallpapers"]["dark"])
                self.assertEqual(ThemeStore(hub.theme).preferences(), cleared)
                with patch.object(hub.theme_store, "_inventory", side_effect=AssertionError("cached GET scanned")):
                    self.assertEqual(json.loads(request(port, "GET", endpoint)[2]), cleared)
                status, _, raw = request(port, "POST", endpoint, {"wallpaper_url": "/theme-custom/wallpaper-dark.png"})
                self.assertEqual((status, json.loads(raw)["wallpaper_url"]), (200, "/theme-custom/wallpaper-dark.png"))
                status, _, raw = request(port, "POST", endpoint + "/upload", PNG,
                                         headers | {"X-HyperADE-Theme-Kind": "wallpaper_dark"})
                uploaded_again = json.loads(raw)
                self.assertEqual((status, uploaded_again["theme"]["wallpapers"]["dark"]),
                                 (201, uploaded_again["url"]))
                self.assertEqual(ThemeStore(hub.theme).preferences(), uploaded_again["theme"])
                for patch_value in ({"wallpapers": {"slate": None}}, {"wallpapers": {"dark": "//example.org/a.png"}},
                                    {"wallpapers": {"dark": "/theme-custom/.env.photo.png"}}):
                    self.assertEqual(request(port, "POST", endpoint, patch_value)[0], 400)
                self.assertEqual(request(port, "POST", endpoint + "/upload", PNG, headers | {
                    "X-HyperADE-Theme-Kind": "wallpaper_dark", "X-HyperADE-Theme-Preset": "light"})[0], 400)
