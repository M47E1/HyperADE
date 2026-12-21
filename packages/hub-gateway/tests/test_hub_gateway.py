import base64
import gzip
import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock, patch

# The repository suite runner tests the standalone hub; exercise the embedded node too.
sys.path.append(str(Path(__file__).resolve().parents[2] / "node-agent"))

from hyperade_adapter_base import EventHub, utc_now
from hyperade_adapter_base.models import curated_models
from hyperade_adapter_base.workspaces import path_workspace
from hyperade_artifact_sandbox import ArtifactMissing, HTML_CSP, SVG_CSP, response_headers
from hyperade_drop import HEADER_OFFSET, HEADER_SESSION
from hyperade_hub_gateway.access import AccessVerifier
from hyperade_hub_gateway.assets import AssetCache, CSP, LOCAL_PREVIEW_CSP, THEME_LIMIT
from hyperade_hub_gateway.gateway import EventLog, Gateway, _lan_source_ip, classify_transport
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode, create_local_node
from hyperade_hub_gateway.remote import PREFIX, CursorReset, RemoteNode, pair_remote_node, reply
from hyperade_hub_gateway.server import GatewayServer, Handler, _request_path
from hyperade_hub_gateway.tailscale import COMMAND, discover_peers
from hyperade_hub_gateway.theme import DEFAULT_THEME, ThemeStore
from hyperade_loopback_auth import (
    HEADER_NONCE,
    HEADER_PROOF,
    HEADER_TOKEN,
    browser_ticket,
    create,
    proof,
)
from hyperade_loopback_auth.fs import write_private
from hyperade_mesh_auth import (
    HEADER_SESSION_ID,
    ClientHello,
    PairingCodeManager,
    SessionAcceptor,
    SessionMacVerifier,
    SessionStore,
    format_public_key,
    generate_keypair,
    parse_public_key,
)
from hyperade_node_agent import NodeApp, NodeServer
from hyperade_protocol import DEFAULT_ALLOWED_CIDRS, encode_json, validate_agent_event, validate_nodes_registry

TOKEN = "01" * 32
DEMO = "/api/nodes/workstation-1"
AGENT = DEMO + "/agents/codex"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jR5kAAAAASUVORK5CYII=")
WEBP = base64.b64decode("UklGRhoAAABXRUJQVlA4TA4AAAAvAAAAAAcQ/Y/+ByKi/w==")


@contextmanager
def running(server):
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@contextmanager
def directory_link(link, target):
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)
    try:
        yield
    finally:
        if os.name == "nt":
            link.rmdir()  # Remove only the junction, never recurse into the target.
        else:
            link.unlink()


def request(port, method, path, body=None, headers=None, *, auth=True):
    headers = ({HEADER_TOKEN: TOKEN} if auth else {}) | (headers or {})
    if isinstance(body, dict):
        body = json.dumps(body).encode()
        headers.setdefault("Content-Type", "application/json")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body, headers)
        with conn.getresponse() as res:
            return res.status, res.headers, res.read()
    finally:
        conn.close()


def read_events(port, path, count, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
    try:
        conn.request("GET", path, headers={HEADER_TOKEN: TOKEN} | (headers or {}))
        with conn.getresponse() as res:
            assert res.status == 200, (res.status, res.read())
            assert res.headers["Content-Type"] == "text/event-stream"
            events = []
            while len(events) < count:
                line = res.readline()
                if not line:
                    raise AssertionError("SSE closed early")
                if line.startswith(b"data:"):
                    events.append(validate_agent_event(json.loads(line[5:])))
            return events
    finally:
        conn.close()


class AssetCacheTests(unittest.TestCase):
    def test_no_walk_through_root_alias_or_indirect_parent(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            web = base / "real" / "web"
            web.mkdir(parents=True)
            (web / "index.html").write_bytes(b"safe")
            self.assertIsNone(AssetCache(web).validation_error)
            with directory_link(base / "alias", web.parent), patch("os.walk") as walk:
                for root in (base / "alias", base / "alias/web", web / "../web", base / "missing"):
                    with self.subTest(root=root):
                        cache = AssetCache(root)
                        self.assertEqual(cache.files, {})
                        self.assertIn("realpath", cache.validation_error)
                        self.assertEqual(cache.get("/", {})[0], 404)
                walk.assert_not_called()

    def test_validation_checks_loaded_index_without_disabling_other_assets(self):
        with tempfile.TemporaryDirectory() as folder:
            web = Path(folder).resolve()
            (web / "app.js").write_bytes(b"js")
            (web / ".env").write_bytes(b"hidden")
            (web / ".ssh").mkdir()
            (web / ".ssh/config").write_bytes(b"hidden")
            for linked in (False, True):
                if linked:
                    os.link(web / ".env", web / "index.html")
                cache = AssetCache(web)
                self.assertIn("/index.html", cache.validation_error)
                self.assertEqual(set(cache.files), {"/app.js"})
                self.assertEqual(cache.get("/app.js", {})[2], b"js")
                self.assertEqual(cache.get("/route", {})[0], 404)

    def test_text_and_markdown_assets_serve_utf8_charset_and_html_csp(self):
        with tempfile.TemporaryDirectory() as folder:
            web = Path(folder).resolve()
            md_bytes = "# 授权与署名\n中文 UTF-8 内容不应回退 GBK。\n".encode("utf-8")
            (web / "index.html").write_bytes("<h1>主页</h1>".encode("utf-8"))
            (web / "LICENSE.md").write_bytes(md_bytes)
            (web / "notes.txt").write_bytes("说明文本".encode("utf-8"))
            (web / "app.js").write_bytes("console.log('中文');".encode("utf-8"))
            (web / "mod.mjs").write_bytes("export const label = '模块';".encode("utf-8"))
            (web / "style.css").write_bytes("body::before{content:'样式';}".encode("utf-8"))
            (web / "data.json").write_bytes('{"title":"数据"}'.encode("utf-8"))
            (web / "manifest.webmanifest").write_bytes('{"name":"HyperADE"}'.encode("utf-8"))
            (web / "icon.svg").write_bytes('<svg xmlns="http://www.w3.org/2000/svg"/>'.encode("utf-8"))

            cache = AssetCache(web)
            self.assertIsNone(cache.validation_error)

            status, headers, body = cache.get("/LICENSE.md", {})
            self.assertEqual((status, headers["Content-Type"], body), (200, "text/markdown; charset=utf-8", md_bytes))
            self.assertEqual(headers["Vary"], "Accept-Encoding")
            self.assertNotIn("Content-Encoding", headers)

            status, headers, gz_body = cache.get("/LICENSE.md", {"Accept-Encoding": "gzip"})
            self.assertEqual((status, headers["Content-Type"], headers["Content-Encoding"], headers["Vary"]),
                             (200, "text/markdown; charset=utf-8", "gzip", "Accept-Encoding"))
            self.assertEqual(gzip.decompress(gz_body), md_bytes)

            status, headers, _ = cache.get("/index.html", {})
            self.assertEqual((status, headers["Content-Type"], headers["Content-Security-Policy"]),
                             (200, "text/html; charset=utf-8", CSP))
            status, headers, _ = cache.get("/index.html", {}, allow_loopback_preview=True)
            self.assertEqual((status, headers["Content-Type"], headers["Content-Security-Policy"]),
                             (200, "text/html; charset=utf-8", LOCAL_PREVIEW_CSP))

            expected_types = {
                "/notes.txt": "text/plain; charset=utf-8",
                "/app.js": "text/javascript; charset=utf-8",
                "/mod.mjs": "text/javascript; charset=utf-8",
                "/style.css": "text/css; charset=utf-8",
                "/data.json": "application/json; charset=utf-8",
                "/manifest.webmanifest": "application/manifest+json; charset=utf-8",
                "/icon.svg": "image/svg+xml; charset=utf-8",
            }
            for path, expected_mime in expected_types.items():
                with self.subTest(path=path):
                    status, headers, _ = cache.get(path, {})
                    self.assertEqual((status, headers["Content-Type"]), (200, expected_mime))
                    self.assertNotIn("Content-Security-Policy", headers)


class GatewayTests(unittest.TestCase):
    def test_duplicate_primary_listener_does_not_replace_loopback_token(self):
        with tempfile.TemporaryDirectory() as directory:
            token_path = Path(directory) / "loopback.token"
            # Redirect persistence to the fixture without exercising platform ACLs.
            with (patch("hyperade_hub_gateway.server.create", wraps=create) as create_token,
                  patch("hyperade_loopback_auth.auth.write_private",
                        side_effect=lambda _path, data: token_path.write_bytes(data)),
                  GatewayServer(("127.0.0.1", 0), Mock()) as primary):
                original = token_path.read_bytes()
                self.assertEqual(original, primary.token.encode("ascii"))
                create_token.reset_mock()

                with self.assertRaises(OSError), GatewayServer(primary.server_address, Mock()):
                    pass
                create_token.assert_not_called()
                self.assertEqual(token_path.read_bytes(), original)

    @contextmanager
    def hub(self, **kwargs):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hub = Gateway(data_dir=root / "data", demo=True, **kwargs)
            with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server:
                yield server.server_port, root, hub

    def test_single_node_without_registry_from_wave_two_adapter(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            adapter = Mock(id="codex")
            adapter.display_name = "Codex"
            adapter.health.return_value = {"online": True}
            adapter.capabilities = {"steer": True}
            adapter.list_workspaces.return_value = [{"id": "test", "name": "Test"}]
            adapter.start_turn.return_value = {"thread_id": "task", "status": "started"}
            adapter.get_thread.side_effect = lambda tid: {"id": tid, "messages": []}
            adapter.answer_approval.return_value = None
            log = EventHub("local", "codex")
            adapter.stream_events = log.stream
            adapter.close = log.close
            hub = Gateway(data_dir=data, local_node=create_local_node(data, adapters={"codex": adapter}))
            with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server:
                port = server.server_port
                self.assertFalse(hub.config.exists())
                state = json.loads(request(port, "GET", "/api/mesh/state")[2])
                self.assertEqual([row["id"] for row in state["nodes"]], ["local"])
                self.assertEqual(state["peers"], [])
                base = "/api/nodes/local"
                self.assertEqual(json.loads(request(port, "GET", base + "/agents/codex/health")[2]),
                                 {"id": "codex", "display_name": "Codex", "online": True, "capabilities": {"steer": True}})
                self.assertEqual(json.loads(request(port, "GET", base + "/agents/codex/workspaces")[2])[0]["id"], "test")
                agent = base + "/agents/codex"
                adapter.capabilities["models"] = True
                adapter.list_models.return_value = curated_models("codex")
                self.assertEqual(json.loads(request(port, "GET", agent + "/models")[2]), curated_models("codex"))
                adapter.list_workspaces.return_value = [{"id": "parent", "name": "Root", "path": str(data.resolve())}]
                adapter.register_workspace.side_effect = lambda path, verify: path_workspace(path)
                status, _, raw = request(port, "POST", agent + "/workspaces", {"name": "new", "parent_id": "parent"})
                self.assertEqual((status, json.loads(raw)["path"]), (201, str(data.resolve() / "new")))
                status, _, raw = request(port, "POST", base + "/media", PNG,
                                         {"Content-Type": "application/octet-stream", "X-HyperADE-Media-Name": "pic.png"})
                self.assertEqual(status, 201)
                self.assertEqual(json.loads(raw)["size"], len(PNG))
                turn = {"prompt": "fixture", "media_ids": [json.loads(raw)["media_id"]]}
                self.assertEqual(request(port, "POST", base + "/agents/codex/turns", turn)[0], 200)
                self.assertEqual(adapter.start_turn.call_args.args[0].attachments[0]["mime"], "image/png")
                thread = base + "/agents/codex/threads/task%2Fone"
                self.assertEqual(json.loads(request(port, "GET", thread)[2])["id"], "task/one")
                for decision in ("accept", "decline", "cancel", {"answers": {"one": "two"}}):
                    req = {"request_id": "r1", "decision": decision}
                    self.assertEqual(request(port, "POST", thread + "/approve", req)[0], 200)
                    adapter.answer_approval.assert_called_with("task/one", "r1", decision)
                self.assertEqual(request(port, "POST", thread + "/approve",
                                         {"request_id": "r1", "decision": "bad"})[0], 400)
                log.publish("turn.started", {}, thread_id="task")
                event, = read_events(port, "/api/events?since=0", 1)
                self.assertEqual((event["node_id"], event["thread_id"]), ("local", "task"))

    def test_optional_node_app_sync_bridge_and_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            app = Mock(node_id="local")
            app.name = "Embedded"
            health = {"online": True, "capabilities": {"approvals": True}}
            app.health.return_value = {"adapters": {"codex": health}}
            app.request.return_value = reply({"ok": True}, 201)
            event = EventHub("local", "codex").publish("turn.started", {}, thread_id="task")
            app.stream_events.return_value = iter([None, event])
            factory = Mock(return_value=app)
            with patch("hyperade_hub_gateway.local.import_module", return_value=SimpleNamespace(NodeApp=factory)):
                node = create_local_node(root, adapters={})
                self.addCleanup(node.close)
                self.assertEqual(node.adapters, {"codex": health})
                body = encode_json({"session_id": "ab" * 16})
                self.assertEqual(node.request("POST", PREFIX + "/drop/finish", {}, body)[0], 201)
                app.request.assert_called_once_with("POST", PREFIX + "/drop/finish", {}, body)
                self.assertEqual(list(node.events(0)), [event.to_dict()])
                self.assertEqual(factory.call_args.kwargs["drop_dir"], root / "drop")
            missing = ModuleNotFoundError(name="hyperade_node_agent")
            with patch("hyperade_hub_gateway.local.import_module", side_effect=missing):
                fallback = create_local_node(root)
                self.assertIsInstance(fallback, UnavailableNode)
                self.assertEqual(fallback.request("POST", PREFIX + "/drop/finish", {}, body)[0], 503)
                fallback.close()

    def test_local_acp_is_registered_without_permission_bypass_by_default(self):
        for env, bypass in (({}, False), ({"HYPERADE_AGY_SKIP_PERMISSIONS": "true"}, False),
                            ({"HYPERADE_AGY_SKIP_PERMISSIONS": "1"}, True)):
            with self.subTest(env=env), patch.dict(os.environ, env), tempfile.TemporaryDirectory() as folder, \
                    patch("hyperade_node_agent.discovery.optional_adapters", return_value=()):
                if not env:
                    os.environ.pop("HYPERADE_AGY_SKIP_PERMISSIONS", None)
                node = create_local_node(Path(folder))
                try:
                    self.assertEqual(list(node.adapters), ["codex", "agy-acp", "claude-code"])
                    adapter = node.app._adapter("agy-acp")
                    self.assertEqual("--dangerously-skip-permissions" in adapter.client.argv, bypass)
                    self.assertEqual(adapter.capabilities["approvals"], not bypass)
                    self.assertIsNone(adapter.client.conn)
                finally:
                    node.close()

    def test_node_defaults_and_discovery_failures_are_symmetric_but_permissions_are_local(self):
        env = {"HYPERADE_AGY_SKIP_PERMISSIONS": "1", "HYPERADE_ENABLE_ADAPTERS": "pi-rpc,dsh"}
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, env), \
                patch("hyperade_adapter_codex.CodexAdapter", side_effect=RuntimeError("broken default")), \
                patch("hyperade_adapter_pi_rpc.PiRpcAdapter", side_effect=RuntimeError("broken optional")):
            data = Path(folder).resolve()
            embedded = create_local_node(data)
            self.addCleanup(embedded.close)
            standalone = NodeApp("desk", data_dir=data, adapters={})
            self.addCleanup(standalone.close)
            standalone.discover_adapters()
            for app in (embedded.app, standalone):
                self.assertEqual(app.drop_dir, data / "drop")
                self.assertEqual(app.artifacts.allowed_roots, (data / "artifacts",))
                ids = list(app.health()["adapters"])
                self.assertEqual(ids[:2], ["agy-acp", "claude-code"])
                self.assertNotIn("pi-rpc", ids)
                self.assertIn("dsh", ids)
            self.assertEqual(list(embedded.adapters), list(standalone.health()["adapters"]))
            self.assertFalse(embedded.adapters["agy-acp"]["capabilities"]["approvals"])
            self.assertTrue(standalone.health()["adapters"]["agy-acp"]["capabilities"]["approvals"])

    def test_local_discovers_installed_enabled_and_custom_adapters(self):
        env = {"HYPERADE_ENABLE_ADAPTERS": " dsh, qwen-code ", "HYPERADE_ACP_CUSTOM":
               '[{"id":"extra","display_name":"Extra","command":"extra-cli","args":["--acp"]}]'}
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, env), \
                patch("hyperade_adapter_acp.adapter.find_cli", side_effect=lambda n, *a, **k:
                      sys.executable if n in ("gemini", "extra-cli") else None), \
                patch("hyperade_adapter_pi_rpc.find_cli", return_value=None), \
                patch("hyperade_adapter_dsh._discover", return_value=([], None)):
            node = create_local_node(Path(folder))
            try:
                adapters = node.adapters
                self.assertEqual(set(adapters), {"codex", "agy-acp", "claude-code", "dsh", "gemini-cli",
                                                 "extra", "qwen-code"})
                self.assertTrue(adapters["extra"]["online"])
                self.assertFalse(adapters["qwen-code"]["online"])
                self.assertFalse(adapters["dsh"]["online"])
            finally:
                node.close()

    def test_nonce_proof_ticket_cookie_and_rejections(self):
        with self.hub() as (port, root, _):
            status, headers, raw = request(port, "GET", "/api/health", headers={HEADER_NONCE: "abc"}, auth=False)
            self.assertEqual(status, 200)
            self.assertEqual(headers[HEADER_PROOF], proof(TOKEN, "abc"))
            self.assertEqual(json.loads(raw), {"ok": True, "service": "hyperade-hub", "version": "1.3.0",
                                                "shell_protocol": 1, "demo_mode": True})
            for method, path in (("GET", "/"), ("GET", "/api/mesh/state"), ("POST", "/api/browser/ticket")):
                self.assertEqual(request(port, method, path, auth=False)[0], 401)
            token_file = root / "private" / "loopback.token"
            write_private(token_file, TOKEN.encode("ascii"))
            ticket = browser_ticket(token_file, port=port)
            self.assertRegex(ticket, "^[0-9a-f]{64}$")
            url = "/?ticket=" + ticket
            status, headers, raw = request(port, "GET", url, auth=False)
            self.assertEqual((status, headers["Location"], raw), (302, "/", b""))
            self.assertRegex(headers["Set-Cookie"], r"^hyperade_session=[0-9a-f]{64}; HttpOnly; SameSite=Strict; Path=/$")
            cookie = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
            self.assertEqual(request(port, "GET", "/", headers=cookie, auth=False)[0], 200)
            self.assertEqual(request(port, "GET", url, headers=cookie, auth=False)[0], 401)
            self.assertEqual(request(port, "POST", "/api/browser/ticket", headers=cookie, auth=False)[0], 401)
            self.assertEqual(request(port, "GET", "/api/mesh/state", headers={"Host": "wrong.example"})[0], 403)
            self.assertEqual(request(port, "POST", "/api/demo/toggle", {"enabled": False},
                                     {"Origin": "https://wrong.example"})[0], 403)

    def test_manifest_requires_session_and_serves_exact_mime(self):
        path = "/manifest.webmanifest"
        manifest = b'{"name":"HyperADE"}'
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "manifest.webmanifest").write_bytes(manifest)
            with self.hub(web_dist=directory) as (port, _, hub):
                status, headers, data = hub.assets.get(path, {})
                self.assertEqual((status, headers["Content-Type"], data),
                                 (200, "application/manifest+json; charset=utf-8", manifest))
                self.assertEqual(request(port, "GET", path, auth=False)[0], 401)
                ticket = request(port, "POST", "/api/browser/ticket")[2].decode("ascii")
                cookie = request(port, "GET", "/?ticket=" + ticket, auth=False)[1]["Set-Cookie"].split(";", 1)[0]
                status, headers, data = request(port, "GET", path, auth=False,
                                                headers={"Cookie": cookie, "Accept-Encoding": "gzip"})
                self.assertEqual((status, headers["Content-Type"], headers["Content-Encoding"]),
                                 (200, "application/manifest+json; charset=utf-8", "gzip"))
                self.assertEqual(gzip.decompress(data), manifest)

    def test_static_precompression_etag_and_spa(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "index.html").write_bytes(b"<h1>home</h1>")
            (root / "assets").mkdir()
            script = root / "assets" / "app-a5c53c18.js"
            script.write_bytes(b"console.log('cache');")
            with self.hub(web_dist=root) as (port, _, hub):
                path = "/assets/" + script.name
                status, headers, raw = request(port, "GET", path, headers={"Accept-Encoding": "br, gzip"})
                self.assertEqual((status, headers["Content-Encoding"], headers["Vary"]), (200, "gzip", "Accept-Encoding"))
                self.assertEqual(raw, hub.assets.files[path][1])
                self.assertEqual(gzip.decompress(raw), script.read_bytes())
                self.assertIn("31536000, immutable", headers["Cache-Control"])
                tag = {"If-None-Match": '"other", ' + headers["ETag"][2:]}
                self.assertEqual(request(port, "GET", path, headers=tag)[0::2], (304, b""))
                self.assertIsNone(request(port, "GET", path, headers={"Accept-Encoding": "gzip;q=0, *;q=1"})[1].get("Content-Encoding"))
                self.assertEqual(request(port, "GET", "/threads/current")[2], b"<h1>home</h1>")
                self.assertEqual(request(port, "GET", "/")[1]["Cache-Control"], "no-cache")
                self.assertEqual(request(port, "HEAD", "/")[1]["Content-Security-Policy"], CSP)
                self.assertEqual(request(port, "GET", "/assets%2F" + script.name)[0], 400)
                self.assertEqual(request(port, "HEAD", path)[2], b"")
                self.assertEqual(request(port, "GET", "/assets/missing.js")[0], 404)
                self.assertEqual(request(port, "GET", "/api/missing")[0], 404)

    def test_symlinks_cannot_escape_static_or_theme_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            web, outside = root / "web", root / "outside"
            web.mkdir()
            outside.mkdir()
            leak = outside / "secret.svg"
            leak.write_bytes(b"not public")
            with directory_link(web / "link", outside), self.hub(web_dist=web) as (port, _, hub):
                hub.theme.rmdir()
                with directory_link(hub.theme, outside):
                    self.assertEqual(request(port, "GET", "/link/secret.svg")[0], 404)
                    self.assertEqual(request(port, "GET", "/theme-custom/secret.svg")[0], 404)
                self.assertEqual(leak.read_bytes(), b"not public")

    def test_demo_turn_resume_approval_artifact_and_drop(self):
        with self.hub() as (port, _, hub):
            state = json.loads(request(port, "GET", "/api/mesh/state")[2])
            self.assertEqual([n["id"] for n in state["nodes"]], ["workstation-1", "laptop-2"])
            self.assertEqual(set(state["nodes"][1]["adapters"]), {"codex", "agy-acp", "claude-code"})
            health = json.loads(request(port, "GET", AGENT + "/health")[2])
            self.assertTrue(health["online"] and health["capabilities"]["approvals"])
            self.assertEqual(health["steer_mode"], "native")
            self.assertTrue(json.loads(request(port, "GET", AGENT + "/threads/release-notes")[2])["messages"])
            turn = json.loads(request(port, "POST", AGENT + "/turns", {"prompt": "Ask for approval"})[2])
            start, delta = read_events(port, "/api/events?since=0", 2)
            self.assertEqual([start["type"], delta["type"]], ["turn.started", "turn.delta"])
            delta2, html, svg, approval = read_events(port, "/api/events?since=0", 4, {"Last-Event-ID": str(delta["seq"])})
            self.assertGreater(delta2["seq"], delta["seq"])
            self.assertEqual(approval["type"], "turn.approval_required")
            self.assertEqual(approval["payload"]["reason"], "Approve simulated action?")
            self.assertEqual(approval["payload"]["text"], approval["payload"]["reason"])
            _, headers, preview = request(port, "GET", html["payload"]["url"])
            self.assertEqual(headers["Content-Security-Policy"], HTML_CSP)
            self.assertIn(b"preview:close", preview)
            self.assertEqual(request(port, "GET", svg["payload"]["url"])[1]["Content-Security-Policy"], SVG_CSP)
            actions = AGENT + "/threads/" + turn["thread_id"]
            self.assertEqual(request(port, "POST", actions + "/steer", {"text": "Use a checklist"})[0], 200)
            self.assertEqual(request(port, "POST", actions + "/approve",
                                     {"request_id": approval["payload"]["request_id"], "decision": "accept"})[0], 200)
            more = read_events(port, f"/api/events?since={approval['seq']}", 2)
            self.assertEqual(more[1]["type"], "turn.completed")
            demo_adapter = hub.simulated["workstation-1"].adapters["codex"]
            for decision in ("decline", "cancel", {"approved": True}, {"answers": {}}):
                with demo_adapter.lock:
                    demo_adapter.active["release-notes"] = {"approval": "fixture", "model": "gpt-5.4",
                                                            "effort": "medium", "files": ()}
                self.assertEqual(request(port, "POST", AGENT + "/threads/release-notes/approve",
                                         {"request_id": "fixture", "decision": decision})[0], 200)
            second = json.loads(request(port, "POST", AGENT + "/turns", {"prompt": "approval"})[2])
            self.assertEqual(request(port, "POST", AGENT + "/threads/" + second["thread_id"] + "/stop", {})[0], 200)
            drop = DEMO + "/drop/"
            init = json.loads(request(port, "POST", drop + "init", {"name": "demo.txt", "size": 4})[2])
            sid = init["session_id"]
            payload = {"session_id": sid}
            self.assertEqual(json.loads(request(port, "POST", drop + "status", payload)[2])["received"], 0)
            h = {"Content-Type": "application/octet-stream", HEADER_SESSION: sid, HEADER_OFFSET: "0"}
            self.assertEqual(json.loads(request(port, "POST", drop + "chunk", b"test", h)[2])["received"], 4)
            self.assertEqual(json.loads(request(port, "POST", drop + "status", payload)[2])["received"], 4)
            self.assertEqual(request(port, "POST", drop + "finish", {"session_id": sid})[0], 201)
            self.assertEqual(request(port, "POST", drop + "status", payload)[0], 404)
            self.assertEqual(json.loads(request(port, "GET", drop + "recent")[2])["files"][0]["name"], "demo.txt")

    def test_demo_workspace_model_and_media_round_trip(self):
        with self.hub() as (port, _, _):
            for aid in ("codex", "agy-acp", "claude-code"):
                status, _, raw = request(port, "GET", DEMO + "/agents/" + aid + "/models")
                self.assertEqual((status, json.loads(raw)), (200, curated_models(aid)))
            workspaces = AGENT + "/workspaces"
            status, _, raw = request(port, "POST", workspaces, {"name": "demo-new", "git_init": True})
            receipt = json.loads(raw)
            self.assertEqual((status, receipt["name"], receipt["git_initialized"]), (201, "demo-new", False))
            self.assertTrue(Path(receipt["path"]).is_absolute())
            self.assertIn(receipt["id"], {row["id"] for row in json.loads(request(port, "GET", workspaces)[2])})
            self.assertEqual(request(port, "POST", workspaces, {"name": "demo-new"})[0], 409)
            self.assertEqual(request(port, "POST", workspaces, {"name": "NUL"})[0], 400)
            status, _, raw = request(port, "POST", DEMO + "/media", PNG,
                                     {"Content-Type": "application/octet-stream", "X-HyperADE-Media-Name": "demo.png"})
            media = json.loads(raw)
            self.assertEqual((status, media), (201, {"media_id": media["media_id"], "name": "demo.png",
                                                      "size": len(PNG), "demo": True}))
            body = {"prompt": "Look at the image", "workspace_id": receipt["id"], "model": "gpt-5.4", "effort": "xhigh"}
            for bad, status, code in (("../bad", 400, "invalid_request"), ("upload-missing", 404, "media_not_found")):
                actual, _, raw = request(port, "POST", AGENT + "/turns", body | {"media_ids": [bad]})
                self.assertEqual((actual, json.loads(raw)["error"]), (status, code))
            status, _, raw = request(port, "POST", AGENT + "/turns", body | {"media_ids": [media["media_id"]]})
            turn = json.loads(raw)
            self.assertEqual((status, turn["model"], turn["effort"]), (200, "gpt-5.4", "xhigh"))
            finished = read_events(port, "/api/events?since=0", 6)[-1]
            self.assertEqual(finished["type"], "turn.completed")
            for word in ("demo.png", "gpt-5.4", "xhigh"):
                self.assertIn(word, finished["payload"]["text"])
            thread = json.loads(request(port, "GET", AGENT + "/threads/" + turn["thread_id"])[2])
            self.assertEqual(thread["workspace_id"], receipt["id"])

    def test_mode_switch_disconnects_previous_history(self):
        local = Mock(node_id="local", adapters={}, drop_enabled=True)
        local.name = "Local"
        local.events.side_effect = lambda since: iter(())
        with self.hub(local_node=local) as (port, _, _):
            request(port, "POST", AGENT + "/turns", {"prompt": "demo"})
            event, = read_events(port, "/api/events?since=0", 1)
            self.assertEqual(request(port, "POST", "/api/demo/toggle", {"enabled": False})[0], 200)
            self.assertEqual(request(port, "GET", f"/api/events?since={event['seq']}")[0], 409)
            self.assertEqual(request(port, "GET", AGENT + "/threads")[0], 404)
            self.assertEqual(json.loads(request(port, "GET", "/api/mesh/state")[2])["nodes"][0]["id"], "local")
            with patch("hyperade_hub_gateway.gateway.HEARTBEAT_INTERVAL", 0.01):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    conn.request("GET", "/api/events", headers={HEADER_TOKEN: TOKEN, "Last-Event-ID": "9999"})
                    with conn.getresponse() as res:
                        self.assertEqual(res.status, 200)
                        self.assertEqual(res.readline(), b"event: heartbeat\n")
                        data = validate_agent_event(json.loads(res.readline()[6:]))
                        self.assertEqual((data["seq"], data["node_id"], data["payload"]), (0, "hub", {}))
                finally:
                    conn.close()

    def test_mesh_state_cursor_replays_approval_published_during_recovery(self):
        with self.hub() as (port, _, hub):
            stale_cursor = hub.log.seq
            hub.log.reset()
            self.assertEqual(request(port, "GET", f"/api/events?since={stale_cursor}")[0], 409)

            status, _, body = request(port, "GET", "/api/mesh/state")
            self.assertEqual(status, 200)
            cursor = json.loads(body)["event_cursor"]
            self.assertIs(type(cursor), int)
            self.assertEqual(cursor, hub.log.seq)

            approval = {"type": "turn.approval_required", "ts": utc_now(), "node_id": "workstation-1",
                        "adapter_id": "codex", "thread_id": "release-notes",
                        "payload": {"request_id": "snapshot-approval", "text": "Approve simulated action?"}}
            peers = hub._peers

            def snapshot_peers():
                hub._publish_demo(approval)
                return peers()

            # Publish at the first step of building the snapshot, before its HTTP response.
            with patch.object(hub, "_peers", side_effect=snapshot_peers):
                status, _, body = request(port, "GET", "/api/mesh/state")
            self.assertEqual(status, 200)
            self.assertEqual(hub.log.seq, cursor + 1)
            recovered = json.loads(body)["event_cursor"]
            self.assertEqual(recovered, cursor)
            event, = read_events(port, f"/api/events?since={recovered}", 1)
            self.assertEqual(event, dict(approval, seq=cursor + 1))

    def test_live_cursor_starts_after_existing_replay_and_offsets_slice(self):
        log, stop = EventLog(), Event()

        def publish(count):
            for _ in range(count):
                log.add({"type": "turn.started"})

        publish(520)
        live = log.read(None, stop)
        publish(2)
        self.assertTrue(next(live).startswith(b"id: 521\n"))
        self.assertTrue(next(live).startswith(b"id: 522\n"))
        replay = log.read(10, stop)
        self.assertEqual([int(next(replay).splitlines()[0][4:]) for _ in range(65)], list(range(11, 76)))

    def test_node_pump_uses_live_edge_if_zero_is_already_evicted(self):
        with self.hub() as (_, _, hub):
            hub.demo_mode = False
            seen = []

            def source(since):
                seen.append(since)
                if since is not None:
                    raise CursorReset()
                yield {"seq": 19, "type": "turn.started"}
                hub.closed.set()

            hub._pump("fixture", source)
            self.assertEqual(seen, [0, None])
            self.assertEqual(hub.log.seq, 1)

    def test_theme_formats_limit_traversal_and_mime(self):
        with self.hub() as (port, _, hub):
            route = "/api/theme/upload"
            self.assertEqual(json.loads(request(port, "GET", "/api/theme")[2]), dict(DEFAULT_THEME, files=[]))
            self.assertEqual(request(port, "POST", "/api/theme", {"preset": "light", "sprite_enabled": True})[0], 200)
            self.assertEqual(request(port, "POST", "/api/theme", {"sprite_enabled": 1})[0], 400)
            self.assertEqual(request(port, "POST", "/api/theme", {"wallpaper_url": "//other.test/x.png"})[0], 400)
            for name, mime, body in (
                ("my%20theme.png", "image/png", PNG),
                ("theme.webp", "image/webp", WEBP),
                ("theme.svg", "image/svg+xml", b'<svg xmlns="http://www.w3.org/2000/svg"/>'),
            ):
                headers = {"X-HyperADE-Filename": name, "Content-Type": mime}
                if mime == "image/png":
                    headers["X-HyperADE-Theme-Kind"] = "wallpaper"
                status, _, result = request(port, "POST", route, body, headers)
                self.assertEqual(status, 201, result)
                result = json.loads(result)
                url = result["url"]
                self.assertTrue(result["ok"])
                self.assertEqual(url, "/theme-custom/" + result["filename"])
                if mime == "image/png":
                    self.assertEqual(result["theme"]["wallpaper_url"], url)
                    self.assertTrue(result["filename"].startswith("theme-my-theme-"))
                status, h, content = request(port, "GET", url)
                self.assertEqual((status, content, h["X-Content-Type-Options"]), (200, body, "nosniff"))
                if mime.endswith("svg+xml"):
                    self.assertEqual(h["Content-Security-Policy"], SVG_CSP)
            self.assertEqual(len(json.loads(request(port, "GET", "/api/theme")[2])["files"]), 3)
            status, _, result = request(port, "POST", route, PNG, {
                "Content-Type": "image/png", "X-HyperADE-Filename": "icon.png",
                "X-HyperADE-Theme-Kind": "node_icon", "X-HyperADE-Node-Id": "workstation-1"})
            self.assertEqual(status, 201, result)
            self.assertEqual(request(port, "POST", route, b"--test--", {"Content-Type": "multipart/form-data; boundary=test"})[0], 415)
            saved = ThemeStore(hub.theme).preferences()
            self.assertEqual(saved["node_icons"], {"workstation-1": json.loads(result)["url"]})
            self.assertEqual(saved["preset"], "light")
            self.assertTrue(saved["sprite_enabled"])
            self.assertEqual(request(port, "GET", "/theme-custom/config.json")[0], 404)
            h = {"X-HyperADE-Filename": "theme.png", "Content-Type": "image/png"}
            self.assertEqual(request(port, "POST", route, headers=h | {"Content-Length": str(THEME_LIMIT + 1)})[0], 413)
            self.assertEqual(request(port, "POST", route, b"<html>", h)[0], 400)
            self.assertEqual(request(port, "POST", route, PNG, h | {"Content-Type": "text/html"})[0], 415)
            self.assertEqual(request(port, "POST", route, PNG, h | {"X-HyperADE-Filename": "../x.png"})[0], 400)
            self.assertEqual(request(port, "POST", route, PNG, h | {"X-HyperADE-Filename": "%2e%2e%2fx.png"})[0], 400)
            self.assertEqual(request(port, "POST", route, PNG, h | {"X-HyperADE-Theme-Kind": "node_icon"})[0], 400)
            self.assertEqual(request(port, "GET", "/theme-custom/%2e%2e/out.png")[0], 400)
            self.assertEqual(request(port, "GET", "/theme-custom/a%2fb.png")[0], 400)
            self.assertEqual(request(port, "GET", AGENT + "/threads/a%2f..%2fb")[0], 400)
            self.assertEqual(request(port, "GET", DEMO + "/agents%2Fcodex/threads/x")[0], 400)
            with patch.object(hub.theme_store, "_inventory", side_effect=AssertionError("Disk scan on cached GET")):
                self.assertEqual(json.loads(request(port, "GET", "/api/theme")[2]), saved)
            for cap, limit in (("THEME_FILES", 4), ("THEME_TOTAL", len(PNG))):
                with patch("hyperade_hub_gateway.theme." + cap, limit):
                    self.assertEqual(request(port, "POST", route, PNG, h)[0], 413)


class DiscoveryAndAccessTests(unittest.TestCase):
    def test_tailscale_discovery_and_cache(self):
        data = {"Self": {"HostName": "hub", "TailscaleIPs": ["fd7a:115c:a1e0::1", "100.64.0.1"], "Online": True},
                "Peer": {"a": {"HostName": "desk", "TailscaleIPs": ["100.64.0.2"], "Online": True, "OS": "windows"},
                         "b": {"HostName": "lap", "TailscaleIPs": ["fd7a:115c:a1e0::3"], "Online": False}}}
        runner = Mock(return_value=subprocess.CompletedProcess(COMMAND, 0, stdout=json.dumps(data).encode()))
        result = discover_peers([{"id": "desk", "tailscale_ip": "100.64.0.2"}], runner=runner)
        self.assertTrue(result["tailscale_available"])
        self.assertEqual(result["self"]["hostname"], "hub")
        self.assertEqual(result["self"]["tailscale_ip"], "100.64.0.1")
        self.assertEqual(result["peers"][0], {"hostname": "desk", "tailscale_ip": "100.64.0.2", "online": True,
                                              "os": "windows", "paired": True, "node_id": "desk"})
        self.assertFalse(result["peers"][1]["online"])
        self.assertFalse(discover_peers([], runner=runner)["peers"][0]["paired"])
        runner.assert_called_once_with(COMMAND, capture_output=True, check=True, timeout=3.0)
        for error in (FileNotFoundError(), subprocess.TimeoutExpired(COMMAND, 3)):
            self.assertFalse(discover_peers([], runner=Mock(side_effect=error))["tailscale_available"])

    def test_access_real_rsa_vectors_and_rejections(self):
        fixture = json.loads(Path(__file__).with_name("rs256_vectors.json").read_text(encoding="utf-8"))
        fetch = Mock(return_value={"keys": [fixture["key"]]})
        verifier = AccessVerifier(enabled=True, issuer="https://example.test", aud="aud-1",
                                  owner_email="owner@example.test", fetcher=fetch, clock=lambda: 1700000060)
        tokens = fixture["tokens"]
        self.assertTrue(verifier.verify(tokens["valid"]))
        for name in ("wrong_aud", "wrong_email", "expired", "future", "wrong_iss", "missing_nbf"):
            self.assertFalse(verifier.verify(tokens[name]), name)
        head, body, sig = tokens["valid"].split(".")
        tampered = ("A" if sig[0] != "A" else "B") + sig[1:]
        self.assertFalse(verifier.verify(f"{head}.{body}.{tampered}"))
        self.assertFalse(AccessVerifier(fetcher=fetch).verify(tokens["valid"]))
        fetch.assert_called_once_with("https://example.test/cdn-cgi/access/certs")

    def test_access_refresh_does_not_block_valid_cached_keys(self):
        fixture = json.loads(Path(__file__).with_name("rs256_vectors.json").read_text(encoding="utf-8"))
        entered, release, cached = Event(), Event(), Event()
        now = [1700000060]

        def refresh(_):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("Refresh fixture not released")
            return {"keys": [fixture["key"]]}

        fetch = Mock(return_value={"keys": [fixture["key"]]})
        verifier = AccessVerifier(enabled=True, issuer="https://example.test", aud="aud-1",
                                  owner_email="owner@example.test", fetcher=fetch, clock=lambda: now[0])
        token = fixture["tokens"]["valid"]
        self.assertTrue(verifier.verify(token))
        fetch.side_effect, now[0] = refresh, now[0] + 6
        workers = [Thread(target=verifier._key, args=(kid,)) for kid in ("fresh", "other")]

        def verify():
            if verifier.verify(token):
                cached.set()

        worker = Thread(target=verify)
        try:
            workers[0].start()
            self.assertTrue(entered.wait(2))
            workers[1].start()
            worker.start()
            self.assertTrue(cached.wait(2))
        finally:
            release.set()
            for thread in [*workers, worker]:
                if thread.ident is not None:
                    thread.join(5)
        self.assertEqual(fetch.call_count, 2)


class MockNodeServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            super().handle_error(request, client_address)


class MockNode(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 5

    def log_message(self, *_):
        pass

    def send(self, value):
        status, headers, body = value
        self.send_response(status)
        for name, val in headers.items():
            self.send_header(name, val)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def dispatch(self):
        srv = self.server
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == PREFIX + "/pair":
            payload = json.loads(raw)
            result = srv.pairing.redeem(payload["code"], payload["peer"])
            if result["paired"]:
                peer = result["peer"]
                srv.keys[peer["id"]] = parse_public_key(peer["public_key"])
            return self.send(reply(result))
        if self.path == PREFIX + "/handshake":
            response, session = srv.acceptor.accept(ClientHello(**json.loads(raw)))
            srv.handshakes.append((session.session_id, self.client_address[1]))
            return self.send(reply(asdict(response)))
        if self.path == PREFIX + "/handshake/v2":
            return self.send(reply({"error": "not_found"}, 404))
        if self.path == PREFIX + "/drop/chunk":
            digest = hashlib.sha256(raw).hexdigest()
            assert digest == self.headers["X-HyperADE-Content-SHA256"]
            metadata = encode_json({"session_id": self.headers[HEADER_SESSION], "offset": int(self.headers[HEADER_OFFSET]),
                                    "length": len(raw), "content_sha256": digest})
            result = srv.mac.verify(self.headers, self.command, self.path,
                                    metadata_sha256=hashlib.sha256(metadata).hexdigest())
        else:
            result = srv.mac.verify(self.headers, self.command, self.path, raw)
        if not result.ok:
            status, headers, data = reply({"error": result.error}, 401)
            return self.send((status, headers | {"X-HyperADE-Auth-Failed": "1"}, data))
        if self.path.partition("?")[0] == PREFIX + "/events":
            if srv.reset_events.is_set() and self.path.endswith("=1") and not srv.reset_seen.is_set():
                srv.reset_seen.set()
                return self.send(reply({"error": "event_cursor_out_of_window"}, 409))
            event = {"node_id": "desk", "seq": 1, "adapter_id": "codex", "thread_id": "task", "ts": utc_now(),
                         "type": "turn.delta", "payload": {"text": "remote"}}
            live = "?" not in self.path and srv.reset_seen.is_set()
            if srv.reset_seen.is_set():
                event["payload"]["text"] = "restarted"
            data = b"id: 1\ndata: " + json.dumps(event).encode() + b"\n\n" if self.path.endswith("=0") or live else b""
            return self.send((200, {"Content-Type": "text/event-stream"}, data))
        srv.calls.append((self.path, self.client_address[1], self.headers[HEADER_SESSION_ID]))
        if self.path == PREFIX + "/status":
            return self.send(reply({"node_id": "desk", "public_key": srv.public_key, "drop_enabled": True, "adapters": {
                "codex": {"online": True, "capabilities": {"steer": True}},
                "extra_acp-2": {"online": True, "display_name": "Fixture ACP"}, "bad/id": {},
            }}))
        if self.path.endswith("/lost"):
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        if self.path.endswith("/approve") and json.loads(raw)["request_id"] == "login":
            return self.send(reply({"error": "auth_required", "message": "private detail"}, 401))
        if self.path.startswith(PREFIX + "/artifacts/html/"):
            h = response_headers("html", "text/html; charset=utf-8", "inline")
            if self.path.endswith("/unsafe"):
                h.pop("Content-Security-Policy")
            return self.send((200, h, b"<h1>artifact</h1>"))
        return self.send(reply({"ok": True}))

    do_GET = do_POST = dispatch


class Wave4ATests(unittest.TestCase):
    @staticmethod
    def empty_events(_since):
        yield from ()

    def saved_registry(self, folder, allowed=None, nodes=(), *, lan_pair=None):
        config = Path(folder) / "config.json"
        hub = {"ingress_mode": "tailscale-direct"}
        if allowed is not None:
            hub["allowed_cidrs"] = allowed
        if lan_pair is not None:
            hub["lan_pair_cidrs"] = lan_pair
        config.write_bytes(encode_json({"schema": 1, "hub": hub, "nodes": list(nodes)}))
        return config

    @contextmanager
    def hub_directory(self):
        # Release every open state.db before Windows removes the directory.
        with tempfile.TemporaryDirectory() as folder, ExitStack() as self.hubs:
            yield folder

    def gateway(self, folder, **kwargs):
        # Supply the test identity in-process; Windows key storage is exercised in other suites.
        seed, _ = generate_keypair()
        with patch("hyperade_hub_gateway.gateway.current", return_value=seed.hex()):
            hub = Gateway(data_dir=folder, **kwargs)
        self.hubs.callback(hub.close)
        return hub

    def assert_pair_contract(self, body):
        schema = Path(__file__).resolve().parents[2] / "protocol" / "schemas" / "mesh.schema.json"
        definitions = json.loads(schema.read_bytes())["$defs"]
        pair = definitions["pairResponse"]
        self.assertLessEqual(set(pair["required"]), body.keys())
        self.assertLessEqual(body.keys(), pair["properties"].keys())
        self.assertIs(body["paired"], True)
        self.assertIn(body["transport"], pair["properties"]["transport"]["enum"])
        self.assertEqual(body["peer"].keys(), set(definitions["peer"]["required"]))

    def test_lan_cidr_eligibility_and_no_outbound_request_before_validation(self):
        for allowed in (None, [*DEFAULT_ALLOWED_CIDRS, "192.168.1.0/24", "fd12::/64"],
                        ["127.0.0.0/8", "0.0.0.0/0", "::/0", "8.8.8.0/24", "192.168.0.0/15"]):
            with self.subTest(allowed=allowed), self.hub_directory() as directory:
                config = self.saved_registry(directory, allowed)
                pair, route, discover = Mock(), Mock(), Mock()
                hub = self.gateway(directory, config=config, local_node=UnavailableNode(),
                                   pair=pair, lan_source_ip=route, discover=discover)
                with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server:
                    for ip in ("192.168.1.2", "fd12::2", "8.8.8.8", "127.0.0.1", "0.0.0.0", "::"):
                        status, _, _ = request(server.server_port, "POST", "/api/mesh/pair",
                                               {"code": "123456", "tailscale_ip": ip})
                        self.assertEqual(status, 400, ip)
                pair.assert_not_called()
                route.assert_not_called()
                discover.assert_not_called()
                self.assertEqual(json.loads(config.read_bytes())["nodes"], [])

        with patch("hyperade_hub_gateway.remote.http.client.HTTPConnection") as dial:
            for allowed in (None, ("0.0.0.0/0",), ("::/0",), ("8.8.8.0/24",), ("192.168.0.0/15",)):
                with self.subTest(low_level=allowed), self.assertRaises(ValueError):
                    pair_remote_node("192.168.1.2", 18090, "123456", {}, allowed_cidrs=allowed)
            dial.assert_not_called()

    def test_explicit_lan_pairs_without_tailscale(self):
        family_cases = (("192.168.1.0/24", "192.168.1.2", "192.168.1.1", "192.168.2.1"),
                        ("fd12::/64", "fd12::2", "fd12::1", "fd13::1"))
        for cidr, target, source, outside in family_cases:
            with self.subTest(cidr=cidr), self.hub_directory() as directory:
                config = self.saved_registry(directory, lan_pair=[cidr])
                _, key = generate_keypair()
                seed, _ = generate_keypair()
                stub = MockNodeServer(("127.0.0.1", 0), MockNode)
                stub.keys = {}
                stub.pairing = PairingCodeManager("desk", "LAN node", format_public_key(key), allowed_cidrs=(cidr,))
                discover = Mock(side_effect=AssertionError("LAN pairing must not call Tailscale"))
                route = Mock(return_value=outside)
                hub = self.gateway(directory, config=config, local_node=UnavailableNode(), discover=discover,
                                   lan_source_ip=route)
                self.assertEqual(tuple(map(str, hub.networks)), DEFAULT_ALLOWED_CIDRS)
                self.assertEqual(tuple(map(str, hub._lan_networks)), (cidr,))
                host = f"[{source}]" if ":" in source else source
                ingress = SimpleNamespace(client_address=(target, 12345), connection=Mock(),
                                          _one=lambda name, default=None: host if name == "Host" else default)
                ingress.connection.getsockname.return_value = (source, 18089)
                self.assertIsNone(Handler._ingress(ingress, hub))
                http_connection = http.client.HTTPConnection

                def dial(host, *args, **kwargs):
                    # Test a private literal without binding a live LAN interface.
                    return http_connection("127.0.0.1" if host == target else host, *args, **kwargs)

                with (running(stub), running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server,
                      patch("hyperade_hub_gateway.gateway.current", return_value=seed.hex()),
                      patch.object(RemoteNode, "events", side_effect=self.empty_events),
                      patch("hyperade_hub_gateway.remote.http.client.HTTPConnection", side_effect=dial) as connection):
                    payload = {"tailscale_ip": target, "port": stub.server_port, "code": stub.pairing.issue().code}
                    self.assertEqual(request(server.server_port, "POST", "/api/mesh/pair", payload)[0], 400)
                    self.assertEqual(stub.keys, {})
                    route.return_value = source
                    status, _, body = request(server.server_port, "POST", "/api/mesh/pair", payload)
                    self.assertEqual(status, 201)
                    peer = {"id": "desk", "name": "LAN node", "public_key": format_public_key(key),
                            "tailscale_ip": target, "port": stub.server_port}
                    self.assertEqual(json.loads(body), {"paired": True, "peer": peer, "transport": "lan"})
                    self.assert_pair_contract(json.loads(body))
                    identity = hub._self(pairing=True)["id"]
                    self.assertIn(identity, stub.keys)
                    self.assertNotIn("local", stub.keys)
                    connection.assert_any_call(target, stub.server_port, timeout=5)
                    saved = validate_nodes_registry(json.loads(config.read_bytes()))
                    self.assertEqual(saved["nodes"][0]["hub_id"], identity)
                    self.assertEqual((saved["schema"], saved["nodes"][0]["kind"], saved["nodes"][0]["transport"]),
                                     (1, "host", "lan"))
                    mesh = json.loads(request(server.server_port, "GET", "/api/mesh/state")[2])
                    remote = next(row for row in mesh["nodes"] if row["id"] == "desk")
                    self.assertEqual((remote["kind"], remote["transport"], remote["rtt_ms"]), ("host", "lan", None))
                route.assert_called_with(target, stub.server_port)
                discover.assert_not_called()

    def test_tailnet_discovery_and_legacy_pair_callback(self):
        with self.hub_directory() as directory:
            _, key = generate_keypair()
            seed, _ = generate_keypair()
            peer = {"id": "desk", "name": "Desk", "public_key": format_public_key(key),
                    "tailscale_ip": "100.64.0.8", "port": 18090}
            discover = Mock(return_value={"self": None, "peers": []})
            pair, route = Mock(side_effect=lambda ip, port, code, local: peer), Mock()
            hub = self.gateway(directory, local_node=UnavailableNode(), discover=discover, pair=pair, lan_source_ip=route)
            with (running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server,
                  patch("hyperade_hub_gateway.gateway.current", return_value=seed.hex()),
                  patch.object(RemoteNode, "events", side_effect=self.empty_events)):
                payload = {"code": "123456", "tailscale_ip": peer["tailscale_ip"]}
                status, _, body = request(server.server_port, "POST", "/api/mesh/pair", payload)
                self.assertEqual((status, json.loads(body)), (503, {"error": "tailscale_unavailable"}))
                pair.assert_not_called()
                discover.return_value["self"] = {"tailscale_ip": "100.64.0.1"}
                status, _, body = request(server.server_port, "POST", "/api/mesh/pair", payload)
                self.assertEqual((status, json.loads(body)), (201, {"paired": True, "peer": peer, "transport": "tailscale"}))
                self.assert_pair_contract(json.loads(body))
                self.assertEqual(pair.call_args.args[3]["tailscale_ip"], "100.64.0.1")
                self.assertFalse(pair.call_args.kwargs)
            route.assert_not_called()

    def test_real_node_pairing_keeps_default_and_overridden_tailnet_descriptors(self):
        loopback = ("127.0.0.0/8",)
        for advertised in ("100.64.0.1", "127.0.0.1"):
            with (self.subTest(advertised=advertised), self.hub_directory() as directory,
                  patch("hyperade_hub_gateway.gateway.TAILNET", loopback),
                  patch("hyperade_hub_gateway.remote.TAILNET", loopback),
                  patch("hyperade_node_agent.app.is_plain_local", return_value=True),
                  patch("hyperade_node_agent.app._private", return_value=True),
                  patch("hyperade_node_agent.app._read_state", side_effect=FileNotFoundError),
                  patch("hyperade_node_agent.app._write_state") as write_state):
                # Only replace platform-specific filesystem checks; use real pair/handshake/status.
                seed, _ = generate_keypair()
                app = NodeApp("desk", data_dir=Path(directory) / "desk", private_seed=seed, adapters={},
                              allowed_roots=(), drop_enabled=False, allowed_cidrs=loopback)
                self.addCleanup(app.close)
                net_override = (patch("hyperade_mesh_auth.pairing._TAILNET", loopback)
                                if advertised == "127.0.0.1" else nullcontext())
                discover = Mock(return_value={"self": {"tailscale_ip": advertised}, "peers": []})
                hub = self.gateway(Path(directory) / "hub", local_node=UnavailableNode(), discover=discover)
                with (net_override, running(NodeServer(app, port=0)) as node,
                      running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server,
                      patch.object(RemoteNode, "events", side_effect=self.empty_events),
                      patch("hyperade_hub_gateway.gateway.current", return_value=hub.seed.hex())):
                    args = {"code": app.issue_pairing_code().code, "tailscale_ip": "127.0.0.1", "port": node.server_port}
                    status, _, body = request(server.server_port, "POST", "/api/mesh/pair", args)
                    self.assertEqual(status, 201, body)
                    self.assert_pair_contract(json.loads(body))
                    written = json.loads(write_state.call_args.args[1])
                    identity = hub.remote["desk"].node_id
                    self.assertRegex(identity, r"^hub-[0-9a-f]{24}$")
                    self.assertEqual(written[identity]["tailscale_ip"], advertised)
                    self.assertEqual(app.allowed_cidrs, loopback)
                    remote = hub.remote["desk"]
                    remote.refresh_adapters()
                    self.assertTrue(remote.sid)
                    self.assertIs(remote.capabilities["telemetry"], True)

    def test_two_default_hubs_can_pair_and_sign_to_the_same_node(self):
        loopback = ("127.0.0.0/8",)
        with (self.hub_directory() as folder, patch("hyperade_hub_gateway.gateway.TAILNET", loopback),
              patch("hyperade_hub_gateway.remote.TAILNET", loopback),
              patch("hyperade_node_agent.app.is_plain_local", return_value=True),
              patch("hyperade_node_agent.app._read_state", side_effect=FileNotFoundError),
              patch("hyperade_node_agent.app._write_state") as write_state,
              patch.object(RemoteNode, "events", side_effect=self.empty_events)):
            root = Path(folder)
            seed, _ = generate_keypair()
            node = NodeApp("local", data_dir=root / "controlled", private_seed=seed, adapters={},
                           embedded=True, drop_enabled=False, allowed_cidrs=loopback)
            identities = []
            with running(NodeServer(node, port=0)) as server:
                for name in ("first", "second"):
                    hub = self.gateway(root / name, local_node=UnavailableNode(),
                                       discover=Mock(return_value={"self": {"tailscale_ip": "100.64.2.1"},
                                                                   "peers": []}))
                    self.assertEqual(hub._self()["id"], "local")
                    with patch("hyperade_hub_gateway.gateway.current", return_value=hub.seed.hex()):
                        status, _, body = hub.pair_node({"code": node.issue_pairing_code().code,
                                                         "tailscale_ip": "127.0.0.1", "port": server.server_port})
                    self.assertEqual(status, 201, body)
                    row, = json.loads(hub.config.read_bytes())["nodes"]
                    identity = row["hub_id"]
                    self.assertEqual(identity, hub._self(pairing=True)["id"])
                    self.assertEqual(hub.remote[node.mesh_node_id].node_id, identity)
                    hub.remote[node.mesh_node_id].refresh_adapters()
                    self.assertTrue(hub.remote[node.mesh_node_id].sid)
                    hub.close()
                    with patch("hyperade_hub_gateway.gateway.current", return_value=hub.seed.hex()):
                        restarted = Gateway(data_dir=root / name, local_node=UnavailableNode())
                    self.hubs.callback(restarted.close)
                    self.assertEqual(restarted.remote[node.mesh_node_id].node_id, identity)
                    self.assertEqual(restarted._self(pairing=True)["id"], identity)
                    restarted.remote[node.mesh_node_id].refresh_adapters()
                    self.assertTrue(restarted.remote[node.mesh_node_id].sid)
                    identities.append(identity)
                self.assertNotEqual(*identities)
                self.assertEqual(set(json.loads(write_state.call_args.args[1])), set(identities))

    def test_registry_without_signing_id_keeps_legacy_local_identity(self):
        with self.hub_directory() as folder, patch.object(RemoteNode, "events", side_effect=self.empty_events):
            root = Path(folder)
            _, other = generate_keypair()
            (root / "nodes.json").write_bytes(encode_json({
                "schema": 1, "hub": {"ingress_mode": "tailscale-direct"},
                "nodes": [{"id": "legacy-peer", "name": "Legacy peer", "tailscale_ip": "127.0.0.1",
                           "port": 19092, "public_key": format_public_key(other), "adapters": [], "drop_enabled": False}],
            }))
            hub = self.gateway(root, local_node=UnavailableNode())
            self.assertEqual(hub.remote["legacy-peer"].node_id, "local")

    def test_unpair_waits_for_reverse_revoke_before_removing_peer(self):
        _, key = generate_keypair()
        peer = {"id": "desk", "name": "Desk", "tailscale_ip": "127.0.0.1", "port": 18090,
                "public_key": format_public_key(key), "adapters": [], "drop_enabled": False,
                "reverse_peer_id": "reverse-desk"}
        for unavailable_attempts in (0, 2):
            with (self.subTest(unavailable_attempts=unavailable_attempts), self.hub_directory() as folder,
                  patch.object(RemoteNode, "events", side_effect=self.empty_events),
                  patch.object(RemoteNode, "revoke", return_value=True) as revoke):
                config = self.saved_registry(folder, nodes=[peer])
                hub = self.gateway(folder, config=config, local_node=UnavailableNode())
                client = hub.remote["desk"]
                for _ in range(unavailable_attempts):
                    status, _, raw = hub.unpair_node("desk")
                    self.assertEqual((status, json.loads(raw)), (503, {"error": "reverse_revoke_unavailable"}))
                    self.assertNotIn("desk", hub.remote)
                    self.assertTrue(client.stopped.is_set())
                    self.assertIn("desk", hub._pending_mesh_cleanup)
                    self.assertEqual(hub._pending_reverse_revokes["desk"], {"reverse-desk"})
                    self.assertEqual(hub.registry["nodes"], [peer])
                    self.assertEqual(json.loads(config.read_bytes())["nodes"], [peer])

                hub.local = EmbeddedNode(Mock(node_id="local"))
                status, _, raw = hub.unpair_node("desk")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(raw), {"unpaired": True, "node_id": "desk",
                                                   "remote_revoked": unavailable_attempts == 0})
                hub.local.app.revoke_peer.assert_called_once_with("reverse-desk", notify=False)
                revoke.assert_called_once_with()
                self.assertNotIn("desk", hub.remote)
                self.assertNotIn("desk", hub._pending_mesh_cleanup)
                self.assertNotIn("desk", hub._pending_reverse_revokes)
                self.assertEqual(hub.registry["nodes"], [])
                self.assertEqual(json.loads(config.read_bytes())["nodes"], [])

    def test_transport_classification_and_udp_route_selection(self):
        for ip, expected in (("127.0.0.2", "loopback"), ("::1", "loopback"), ("100.64.0.2", "tailscale"),
                             ("fd7a:115c:a1e0::2", "tailscale"), ("fd12::2", "lan"), ("10.0.0.2", "lan")):
            self.assertEqual(classify_transport(ip), expected)
        for ip, family in (("192.168.1.2", socket.AF_INET), ("fd12::2", socket.AF_INET6)):
            with patch("hyperade_hub_gateway.gateway.socket.socket") as factory:
                with_socket = factory.return_value.__enter__.return_value
                with_socket.getsockname.return_value = (ip, 54321)
                self.assertEqual(_lan_source_ip(ip, 18090), ip)
                factory.assert_called_once_with(family, socket.SOCK_DGRAM)
                with_socket.connect.assert_called_once_with((ip, 18090))
                with_socket.send.assert_not_called()

    def test_v1_and_configured_nodes_runtime_fields_and_offline(self):
        with self.hub_directory() as directory:
            _, key = generate_keypair()
            peer = {"id": "desk", "name": "Desk", "public_key": format_public_key(key), "adapters": ["codex"],
                    "tailscale_ip": "192.168.1.4", "port": 18090, "drop_enabled": True}
            endpoint = dict(peer, id="compute", tailscale_ip="100.64.0.3", kind="endpoint", transport="lan",
                            capabilities={"compute": True, "drop": True})
            config = self.saved_registry(directory, nodes=[peer, endpoint])
            with patch.object(RemoteNode, "events", side_effect=self.empty_events):
                hub = self.gateway(directory, config=config, local_node=UnavailableNode())
                local, v1, ep = hub.state()["nodes"]
                self.assertEqual((local["kind"], local["transport"], local["rtt_ms"], local["online"]),
                                 ("host", "loopback", None, False))
                self.assertEqual((v1["kind"], v1["transport"], v1["rtt_ms"]), ("host", "lan", None))
                self.assertEqual(v1["capabilities"], {"compute": False, "agents": False, "drop": False, "telemetry": True})
                self.assertEqual((ep["kind"], ep["transport"]), ("endpoint", "lan"))
                self.assertEqual(ep["capabilities"], {"compute": True, "agents": False, "drop": False, "telemetry": False})
                self.assertNotIn("compute", ep)
                self.assertEqual(json.loads(config.read_bytes())["nodes"][0], peer)

    def test_local_only_and_demo_runtime_fields(self):
        with self.hub_directory() as directory:
            app = Mock(node_id="local", drop_enabled=True)
            app.name = "Embedded"
            app.health.return_value = {"adapters": {"codex": {"id": "codex"}}, "extensions": {}}
            hub = self.gateway(directory, local_node=EmbeddedNode(app))
            local, = hub.state()["nodes"]
            self.assertEqual((local["kind"], local["transport"], local["rtt_ms"], local["online"]),
                             ("host", "loopback", 0.0, True))
            self.assertEqual(local["capabilities"], {"compute": False, "agents": True, "drop": True, "telemetry": True})
        with self.hub_directory() as directory:
            demo = self.gateway(directory, demo=True)
            for row, latency in zip(demo.state()["nodes"], (("workstation-1", "loopback", 0.0),
                                                           ("laptop-2", "tailscale", 2.4)), strict=True):
                self.assertEqual((row["id"], row["transport"], row["rtt_ms"]), latency)
                self.assertEqual(row["kind"], "host")
                self.assertEqual(row["capabilities"], {"compute": False, "agents": True, "drop": True, "telemetry": True})

    def test_remote_rtt_and_safe_status_projection(self):
        with self.hub_directory() as directory, patch.object(RemoteNode, "events", side_effect=self.empty_events):
            _, key = generate_keypair()
            peer = {"id": "desk", "name": "Desk", "public_key": format_public_key(key), "adapters": ["codex"],
                    "tailscale_ip": "100.64.0.2", "port": 18090, "drop_enabled": False}
            hub = self.gateway(directory, config=self.saved_registry(directory, nodes=[peer]), local_node=UnavailableNode())
            remote = hub.remote["desk"]
            compute = {"provider": "local", "gpu_name": "GPU", "vram_used_mb": 20, "vram_total_mb": 24,
                       "model_id": "model-1", "tok_s": 2.2, "openai_proxy_ready": True, "bound_consumers": ["local"]}
            status = {"node_id": "desk", "public_key": peer["public_key"], "adapters": {"codex": {}},
                      "drop_enabled": True, "capabilities": {"compute": True, "agents": False, "telemetry": False,
                                                            "drop": False, "extra": True},
                      "compute": dict(compute, extra="not published")}
            remote._set_connected(True)
            with (patch.object(remote, "request", return_value=reply(status)),
                  patch("hyperade_hub_gateway.remote.time.perf_counter", side_effect=(1, 1.00244))):
                remote.refresh_adapters()
            row = hub.state()["nodes"][1]
            self.assertEqual((row["transport"], row["online"], row["rtt_ms"]), ("tailscale", True, 2.4))
            self.assertEqual(row["capabilities"], {"compute": True, "agents": False, "drop": True, "telemetry": True})
            self.assertEqual(row["compute"], compute)
            row["compute"]["bound_consumers"].clear()
            self.assertEqual(remote.compute, compute)
            with patch.object(remote, "request", return_value=reply(dict(
                    status, capabilities={"agents": 0}, compute={"vram_used_mb": True, "tok_s": -1,
                    "bound_consumers": [{"invalid": True}], "openai_proxy_ready": 1, "provider": "bad\nvalue"}))):
                remote.refresh_adapters()
            row = hub.state()["nodes"][1]
            self.assertNotIn("compute", row)
            self.assertEqual(row["capabilities"], {"compute": False, "agents": True, "drop": True, "telemetry": True})
            remote._set_connected(False)
            self.assertIsNone(remote.rtt_ms)
            self.assertIsNone(hub.state()["nodes"][1]["rtt_ms"])


class RemoteTests(unittest.TestCase):
    def test_event_stream_opts_into_wave_1b_and_accepts_legacy_nodes(self):
        seed, key = generate_keypair()
        client = RemoteNode({"id": "desk", "public_key": format_public_key(key), "adapters": ["codex"]}, "local", seed)
        self.addCleanup(client.close)
        stream = Mock(status=200)
        stream.headers.get_content_type.return_value = "text/event-stream"
        source = EventHub("desk", "codex")
        block = {"turn_id": "t", "op": "append", "block": {"kind": "text", "text": "ok"}}
        for kind, payload in [("turn.delta", {"delta": "ok"}), ("turn.block", block)]:
            event = source.publish(kind, payload, thread_id="fixture").to_dict()
            stream.readline.side_effect = [b"data: " + json.dumps(event).encode() + b"\n", b"\n", b""]
            with patch.object(client, "_signed", return_value=nullcontext(stream)) as request, patch.object(client, "schedule_adapters"):
                self.assertEqual(list(client.events(0)), [event])
                self.assertEqual(request.call_args.args[2]["X-HyperADE-Event-Version"], "1b")

    def test_unpair_real_node_drop_status_and_rotate_remote_key(self):
        loopback = ("127.0.0.0/8",)
        local = UnavailableNode()
        with (tempfile.TemporaryDirectory() as directory,
              patch("hyperade_hub_gateway.remote.TAILNET", loopback),
              patch("hyperade_hub_gateway.gateway.TAILNET", loopback)):
            root = Path(directory).resolve()
            hub = Gateway(data_dir=root / "hub", local_node=local,
                          discover=lambda _: {"self": {"tailscale_ip": "100.64.0.1"}, "peers": []})
            with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server:
                port = server.server_port
                unpair = "/api/mesh/unpair"
                self.assertEqual(request(port, "POST", unpair, {"node_id": "local"})[0], 400)
                self.assertEqual(request(port, "POST", unpair, {"node_id": "unknown"})[0], 404)
                hub.toggle_demo(True)
                self.assertEqual(request(port, "POST", unpair, {"node_id": "workstation-1"})[0], 409)
                hub.toggle_demo(False)
                pubkeys = []
                for index in range(2):
                    app = NodeApp("desk", data_dir=root / f"desk-{index}", drop_dir=root / "incoming",
                                  adapters={}, allowed_cidrs=loopback)
                    remote_server = NodeServer(app, port=0)
                    with running(remote_server), patch.object(RemoteNode, "schedule_adapters"):
                        target = {"tailscale_ip": "127.0.0.1", "port": remote_server.server_port,
                                  "code": app.issue_pairing_code().code}
                        self.assertEqual(request(port, "POST", "/api/mesh/pair", target)[0], 201)
                        old = hub.remote["desk"]
                        pubkeys.append(old.peer["public_key"])
                        pending = json.loads(request(port, "GET", "/api/mesh/state")[2])["nodes"][-1]
                        self.assertEqual((pending["adapters"], pending["extensions"], pending["drop_enabled"]),
                                         ([], {}, False))
                        prefix = "/api/nodes/desk/drop/"
                        self.assertEqual(request(port, "GET", prefix + "recent")[0], 404)
                        old.refresh_adapters()
                        self.assertTrue(old.drop_enabled)
                        self.assertEqual(request(port, "GET", prefix + "recent")[0], 200)
                        artifacts = app.data_dir / "artifacts"
                        artifacts.mkdir(exist_ok=True)
                        for name, body in (("preview.html", b"<h1>report</h1>"), ("preview.png", PNG)):
                            path = artifacts / name
                            path.write_bytes(body)
                            _, url, _ = app.artifacts.mint(path)
                            self.assertEqual(request(port, "GET", url)[::2], (200, body))
                        outside = app.data_dir / "outside.html"
                        outside.write_bytes(b"not granted")
                        with self.assertRaises(ArtifactMissing):
                            app.artifacts.mint(outside)
                        code, _, raw = request(port, "POST", prefix + "init", {"name": "item.txt", "size": 3})
                        self.assertEqual(code, 201)
                        sid = json.loads(raw)["session_id"]
                        headers = {HEADER_SESSION: sid, HEADER_OFFSET: "0", "Content-Type": "application/octet-stream"}
                        self.assertEqual(request(port, "POST", prefix + "chunk", b"ab", headers)[0], 200)
                        code, _, raw = request(port, "POST", prefix + "status", {"session_id": sid})
                        self.assertEqual((code, json.loads(raw)["received"]), (200, 2))
                        self.assertEqual(request(port, "POST", prefix + "status?other=1", {"session_id": sid})[0], 404)
                        self.assertEqual(request(port, "POST", prefix + "status", {"session_id": "ff" * 16})[0], 404)
                        if index == 0:
                            code, _, raw = request(port, "POST", unpair, {"node_id": "desk"})
                            self.assertEqual((code, json.loads(raw)), (200, {
                                "node_id": "desk", "unpaired": True, "remote_revoked": True}))
                            self.assertFalse(old.pump.is_alive())
                            self.assertEqual(json.loads((app.data_dir / "peers.json").read_bytes()), {})
                    self.assertEqual("desk" in hub.remote, index == 1)
                self.assertNotEqual(*pubkeys)
                code, _, raw = request(port, "POST", unpair, {"node_id": "desk"})
                self.assertEqual((code, json.loads(raw)), (200, {
                    "node_id": "desk", "unpaired": True, "remote_revoked": False}))
                self.assertFalse(old.pump.is_alive())
                self.assertEqual(json.loads(hub.config.read_bytes())["nodes"], [])
                self.assertEqual(request(port, "GET", "/api/nodes/desk/agents/codex/health")[0], 404)

    def test_custom_adapter_route_preserves_encoded_thread_only(self):
        with tempfile.TemporaryDirectory() as directory, closing(Gateway(data_dir=directory, demo=True)) as hub:
            route = DEMO + "/agents/custom_acp-2/threads/a%2Fb"
            self.assertTrue(_request_path(route).endswith("/threads/a/b"))
            node, target = hub.route_node("GET", route, "")
            self.assertIs(node, hub.simulated["workstation-1"])
            self.assertEqual(target, PREFIX + "/agents/custom_acp-2/threads/a%2Fb")
            for bad in ("bad%2Facp", "bad.acp", "Custom"):
                with self.assertRaises(ValueError):
                    _request_path(route.replace("custom_acp-2", bad))
            with self.assertRaises(ValueError):
                _request_path(route.replace("a%2Fb", "a%2F..%2Fb"))


    def test_remote_adapter_snapshot_only_extends_valid_ids_for_the_paired_target(self):
        seed, key = generate_keypair()
        row = {"id": "desk", "name": "Desk", "tailscale_ip": "100.64.0.2", "port": 18090,
               "public_key": format_public_key(key), "adapters": ["codex"], "drop_enabled": False}
        client = RemoteNode(row, "local", seed)
        with tempfile.TemporaryDirectory() as directory:
            hub = Gateway(data_dir=directory, demo=True)
            try:
                hub.demo_mode = False
                hub.local = Mock(adapters={})
                hub.local.name = "Local"
                hub.registry["nodes"] = [row]
                hub.remote["desk"] = client
                adapters = {"codex": {}, "claude-code": {}, "extra_acp": {"display_name": "Extra"}, "bad/path": {}}
                snapshot = {"node_id": "desk", "public_key": row["public_key"], "adapters": adapters}
                with patch.object(client, "request", return_value=reply(dict(snapshot, public_key="mismatch"))):
                    with self.assertRaises(ValueError):
                        client.refresh_adapters()
                self.assertEqual(client.adapters, {})
                self.assertFalse(client.drop_enabled)
                with patch.object(client, "request", return_value=reply(dict(snapshot, drop_enabled=True))) as fetch:
                    client.refresh_adapters()
                fetch.assert_called_once_with("GET", PREFIX + "/status", {}, None, metadata=False)
                self.assertEqual(hub.state()["nodes"][-1]["adapters"], [{"id": "codex"}])
                drop = "/api/nodes/desk/drop/recent"
                self.assertTrue(hub.state()["nodes"][-1]["drop_enabled"])
                self.assertIs(hub.route_node("GET", drop, "")[0], client)
                for value in (False, "false", 1, None):
                    with patch.object(client, "request", return_value=reply(dict(snapshot, drop_enabled=value))):
                        client.refresh_adapters()
                    self.assertIs(hub.state()["nodes"][-1]["drop_enabled"], False)
                    self.assertIsNone(hub.route_node("GET", drop, "")[0])
                path = "/api/nodes/desk/agents/extra_acp/threads/a%2Fb"
                for denied in (path, path.replace("desk", "other"), path.replace("extra_acp", "claude-code"),
                               path.replace("extra_acp", "bad%2Fpath")):
                    self.assertIsNone(hub.route_node("GET", denied, "")[0])
            finally:
                hub.close()

    def test_remote_probe_respects_explicit_adapter_allowlist(self):
        from hyperade_protocol import ADAPTER_IDS

        seed, key = generate_keypair()
        hub = Gateway.__new__(Gateway)
        hub.demo_mode, hub.local_id = False, "local"
        for configured, aid, allowed in ((["codex", "dsh"], "goose", False), (["codex", "dsh"], "codex", True),
                                         (list(ADAPTER_IDS), "goose", True)):
            with self.subTest(configured=configured, aid=aid):
                row = {"id": "desk", "public_key": format_public_key(key), "adapters": configured}
                client = RemoteNode(row, hub.local_id, seed)
                self.addCleanup(client.close)
                hub.remote = {"desk": client}
                suffix = f"/agents/{aid}/probe"
                self.assertEqual(hub.route_node("POST", "/api/nodes/desk" + suffix, ""),
                                 (client, PREFIX + suffix) if allowed else (None, ""))

    def test_default_registry_lists_discover_builtin_and_custom_adapters(self):
        from hyperade_protocol import ADAPTER_IDS

        seed, key = generate_keypair()
        row = {"id": "desk", "public_key": format_public_key(key)}
        previous = ["codex", "agy-acp", "claude-code", "opencode", "gemini-cli", "kimi-code", "qwen-code", "pi-rpc", "dsh"]
        valid = {"codex", "pi-rpc", "dsh", "goose", "custom_acp"}
        reported = {aid: {} for aid in valid} | {"bad/id": {}, "malformed": []}
        snapshot = reply(dict(row, node_id="desk", adapters=reported))
        for configured, expected in ((["agy-acp", "claude-code", "codex"], valid), (previous, valid),
                                     (list(ADAPTER_IDS), valid), (["custom_acp"], {"custom_acp"}),
                                     (["codex", "dsh"], {"codex", "dsh"})):
            with self.subTest(configured=configured):
                client = RemoteNode(dict(row, adapters=configured, drop_enabled=True), "local", seed)
                self.addCleanup(client.close)
                self.assertEqual(client.adapters, {})
                self.assertFalse(client.drop_enabled)
                with patch.object(client, "request", return_value=snapshot):
                    client.refresh_adapters()
                self.assertEqual(set(client.adapters), expected)
                self.assertFalse(client.drop_enabled)

    def test_slow_metadata_is_coalesced_and_does_not_hold_the_pump(self):
        seed, key = generate_keypair()
        client = RemoteNode({"id": "desk", "public_key": format_public_key(key), "adapters": ["codex"]}, "local", seed)
        entered, release, delivered, done = Event(), Event(), Event(), Event()
        event = {"node_id": "desk", "adapter_id": "codex", "thread_id": "task", "ts": utc_now(), "payload": {}}

        def slow(*, metadata):
            self.assertTrue(metadata)
            entered.set()
            release.wait(5)
            done.set()

        def source(since):
            yield dict(event, type="heartbeat", seq=0)
            if not entered.wait(2):
                return
            client._next_refresh = 0  # Another refresh becomes due while the first is still running.
            yield dict(event, type="turn.delta", seq=1)
            yield dict(event, type="turn.approval_required", seq=2)
            delivered.set()

        with tempfile.TemporaryDirectory() as directory:
            hub = Gateway(data_dir=directory, demo=True)
            hub.demo_mode = False
            hub.remote["desk"] = client
            with patch.object(client, "refresh_adapters", side_effect=slow) as refresh:
                worker = Thread(target=hub._pump, args=("desk", source, client), daemon=True)
                worker.start()
                try:
                    self.assertTrue(delivered.wait(2))
                    self.assertFalse(done.is_set())
                    self.assertEqual(refresh.call_count, 1)
                    self.assertEqual(hub.log.seq, 2)
                finally:
                    hub.close()
                    release.set()
                    worker.join(3)
                self.assertTrue(done.wait(2))

    def test_pair_hot_load_one_handshake_verified_forward_and_no_unknown_replay(self):
        seed, key = generate_keypair()
        remote = MockNodeServer(("127.0.0.1", 0), MockNode)
        remote.calls, remote.handshakes, remote.keys = [], [], {}
        remote.reset_events, remote.reset_seen = Event(), Event()
        remote.store = SessionStore()
        remote.mac = SessionMacVerifier(remote.store)
        remote.acceptor = SessionAcceptor("desk", seed, remote.keys.get, remote.store)
        public = format_public_key(key)
        remote.public_key = public
        remote.pairing = PairingCodeManager("desk", "Remote workstation", public)
        code = remote.pairing.issue().code
        loopback = ("127.0.0.0/8",)
        with (tempfile.TemporaryDirectory() as directory, running(remote),
              patch("hyperade_hub_gateway.remote.TAILNET", loopback), patch("hyperade_hub_gateway.gateway.TAILNET", loopback)):
            discover = Mock(return_value={"self": {"tailscale_ip": "100.64.0.1"}, "peers": []})
            local = Mock(node_id="local", adapters={}, drop_enabled=True)
            local.name = "Local"
            local.events.side_effect = lambda since: iter(())
            hub = Gateway(data_dir=directory, local_node=local, discover=discover)
            with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server:
                port = server.server_port
                config = {"tailscale_ip": "127.0.0.1", "port": remote.server_port, "code": code}
                nested = {"code": code, "peer": {"tailscale_ip": "127.0.0.1", "port": remote.server_port, "name": "Desk"}}
                self.assertEqual(request(port, "POST", "/api/mesh/pair", nested)[0], 201)
                self.assertEqual(request(port, "POST", "/api/mesh/pair", config)[0], 409)
                registry = validate_nodes_registry(json.loads(hub.config.read_bytes()))
                self.assertEqual(registry["nodes"][0]["public_key"], public)
                self.assertFalse(registry["nodes"][0]["drop_enabled"])
                event, = read_events(port, "/api/events?since=0", 1)
                self.assertEqual((event["node_id"], event["payload"]["text"]), ("desk", "remote"))
                deadline = monotonic() + 4
                while not hub.remote["desk"].adapters and monotonic() < deadline:
                    sleep(.01)
                self.assertIn(PREFIX + "/status", [path for path, *_ in remote.calls])
                route = "/api/nodes/desk/agents/codex/threads?limit=3"
                self.assertEqual(request(port, "GET", route)[0], 200)
                self.assertEqual(request(port, "GET", route)[0], 200)
                self.assertEqual(len(remote.handshakes), 1)
                calls = [call for call in remote.calls if call[0].endswith("/threads?limit=3")]
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[0], calls[1])
                self.assertEqual(calls[0][2], remote.handshakes[0][0])
                health = request(port, "GET", "/api/nodes/desk/agents/codex/health")
                self.assertEqual(json.loads(health[2]), {"online": True, "capabilities": {"steer": True}})
                self.assertNotIn(PREFIX + "/health", [path for path, *_ in remote.calls])
                mesh = json.loads(request(port, "GET", "/api/mesh/state")[2])
                advertised = next(node["adapters"] for node in mesh["nodes"] if node["id"] == "desk")
                self.assertIn({"id": "extra_acp-2", "online": True, "display_name": "Fixture ACP"}, advertised)
                self.assertNotIn("bad/id", {row["id"] for row in advertised})
                self.assertEqual(request(port, "GET", "/api/nodes/desk/agents/extra_acp-2/threads/task%2Fpart")[0], 200)
                self.assertEqual(request(port, "GET", "/api/nodes/desk/agents/not_advertised/threads")[0], 404)
                self.assertEqual(request(port, "GET", "/api/nodes/not-paired/agents/extra_acp-2/threads")[0], 404)
                self.assertEqual(request(port, "GET", "/api/nodes/desk/agents/bad%2Facp/threads")[0], 400)
                remote.reset_events.set()
                recovered, = read_events(port, f"/api/events?since={event['seq']}", 1)
                self.assertEqual(recovered["payload"]["text"], "restarted")
                approve = "/api/nodes/desk/agents/codex/threads/task%2Fpart/approve"
                status, _, raw = request(port, "POST", approve, {"request_id": "login", "decision": "accept"})
                self.assertEqual((status, json.loads(raw)), (401, {"error": "auth_required"}))
                self.assertEqual(sum(target.endswith("/approve") for target, _, _ in remote.calls), 1)
                self.assertEqual(len(remote.handshakes), 1)
                remote.store.revoke(remote.handshakes[0][0])
                self.assertEqual(request(port, "POST", approve, {"request_id": "ok", "decision": {"answers": {}}})[0], 200)
                self.assertEqual(len(remote.handshakes), 2)
                self.assertEqual(sum(target.endswith("/approve") for target, _, _ in remote.calls), 2)
                h = {HEADER_SESSION: "ab" * 16, HEADER_OFFSET: "0", "Content-Type": "application/octet-stream"}
                chunk, client = "/api/nodes/desk/drop/chunk", hub.remote["desk"]
                forward = client.request

                def in_memory(method, target, headers, body, **kwargs):
                    self.assertFalse(body._rolled)
                    return forward(method, target, headers, body, **kwargs)

                with patch.object(client, "request", side_effect=in_memory):
                    self.assertEqual(request(port, "POST", chunk, b"x" * (8 << 20), h)[0], 200)
                for _ in range(4):
                    self.assertTrue(server.drop_spools.acquire(blocking=False))
                try:
                    self.assertEqual(request(port, "POST", chunk, b"payload", h)[0], 429)
                finally:
                    for _ in range(4):
                        server.drop_spools.release()
                artifact = "/api/nodes/desk/artifacts/html/"
                self.assertEqual(request(port, "GET", artifact + "safe")[1]["Content-Security-Policy"], HTML_CSP)
                self.assertEqual(request(port, "GET", artifact + "unsafe")[0], 502)
                self.assertIsInstance(client, RemoteNode)
                with self.assertRaises((http.client.RemoteDisconnected, OSError)):
                    client.request("POST", PREFIX + "/lost", {}, b"{}")
                self.assertEqual(sum(target.endswith("/lost") for target, _, _ in remote.calls), 1)


if __name__ == "__main__":
    unittest.main()
