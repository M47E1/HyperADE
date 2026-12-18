import os
import re
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext, redirect_stderr
from dataclasses import asdict
from datetime import timedelta
from email.message import Message
from io import StringIO
from pathlib import Path
from queue import Queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import quote, urlencode

from hyperade_adapter_base import AdapterError, utc_now
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
from hyperade_hub_gateway.notify import NOTIFY_LIMIT, NotifyStore
from hyperade_hub_gateway.remote import MEDIA_LIMIT, PREFIX, RemoteNode, reply
from hyperade_hub_gateway.server import GatewayServer
from hyperade_mesh_auth import (ClientHello, SessionAcceptor, SessionMacVerifier, SessionStore, format_public_key,
                                generate_keypair)
from hyperade_node_agent import NodeApp, NodeServer
from hyperade_notify.channels import NotifyDeliveryError
from hyperade_protocol import decode_json

from test_hub_gateway import TOKEN, request, running

HANDOFF = "/api/drop/handoff"
NOTIFY = "/api/notify/config"
TEST_SEND = "/api/notify/test"
QR = "/api/onboarding/qr"
AGENT = "/api/nodes/workstation-1/agents/codex/git/"
ROOT = Path(__file__).resolve().parents[3]


class GatewayRoutes(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))

    def hub(self, *, demo=False, **kwargs):
        hub = Gateway(data_dir=self.root / "hub", demo=demo, **kwargs)
        self.stack.callback(hub.close)
        server = self.stack.enter_context(running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)))
        return hub, server.server_port

    def stub_hub(self, **kwargs):
        # No mesh identity file should be read for tests without an actual peer.
        with patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError):
            return self.hub(local_node=UnavailableNode(), **kwargs)

    def signed_node(self, hub, key, **handlers):
        seed, public = generate_keypair()
        sessions = SessionStore()
        acceptor = SessionAcceptor(key, seed, {hub.local_id: hub.public}.get, sessions)

        def handshake(payload):
            response, _ = acceptor.accept(ClientHello(**payload))
            return asdict(response)

        app = SimpleNamespace(node_id=key, allowed_cidrs=("127.0.0.0/8",), close=Mock(), accept_handshake=handshake,
                              health=lambda: dict(node_id=key, public_key=format_public_key(public),
                                                  adapters={}, drop_enabled=key == "source"),
                              _sessions=sessions, mac_verifier=SessionMacVerifier(sessions), **handlers)
        server = self.stack.enter_context(running(NodeServer(app, port=0)))
        peer = dict(id=key, name=key.title(), public_key=format_public_key(public), adapters=[],
                    tailscale_ip="127.0.0.1", port=server.server_port, drop_enabled=(key == "source"))
        return peer

    def test_demo_git_routes_get_only_and_no_filesystem(self):
        _, port = self.hub(demo=True)
        query = "?workspace_id=sample-project"
        with patch("hyperade_git_diff.workspace_diff", side_effect=AssertionError("real Git called")), \
                patch("hyperade_git_diff.workspace_summary", side_effect=AssertionError("real Git called")):
            status, _, data = request(port, "GET", AGENT + "summary" + query)
            summary = decode_json(data)
            self.assertEqual((status, summary["workspace_name"], summary["branch"]), (200, "Sample project", "main"))
            self.assertEqual(summary["counts"], {"staged": 1, "unstaged": 1, "untracked": 1, "conflicted": 0})
            for scope, extra, expected in (("staged", "", ["app.py"]), ("unstaged", "", ["docs/status.txt"]),
                                            ("all", "&include_untracked=1", ["app.py", "docs/status.txt", "notes.txt"]),
                                            ("all", "&path=notes.txt", ["notes.txt"])):
                status, _, data = request(port, "GET", AGENT + "diff" + query + f"&scope={scope}" + extra)
                self.assertEqual((status, [row["path"] for row in decode_json(data)["files"]]), (200, expected))
            for suffix, status in (("summary", 400), ("summary?workspace_id=", 400), ("summary" + query + "&extra=1", 400),
                                   ("summary?" + urlencode({"workspace_id": str(self.root)}), 404),
                                   ("diff" + query + "&path=..%2Fprivate", 400),
                                   ("diff" + query + "&include_untracked=2", 400),
                                   ("diff" + query + "&scope=wild", 400)):
                self.assertEqual(request(port, "GET", AGENT + suffix)[0], status)
            self.assertEqual(request(port, "POST", AGENT + "diff" + query, {})[0], 404)
            self.assertEqual(request(port, "HEAD", AGENT + "summary" + query)[0], 405)

    def test_demo_drop_handoff_only_simulated_nodes_and_no_raw_browser_route(self):
        hub, port = self.hub(demo=True)
        source, target = hub.simulated.values()
        filename = "sample 1.txt"
        source.recent.extend([{"name": filename, "size": 13}, {"name": "big.txt", "size": MEDIA_LIMIT + 1}])
        payload = dict(source_node_id=source.node_id, target_node_id=source.node_id, filename=filename)
        for receiver, mode in ((source, "local_stage"), (target, "remote_relay")):
            status, _, data = request(port, "POST", HANDOFF, payload | {"target_node_id": receiver.node_id})
            saved = decode_json(data)
            self.assertEqual((status, saved["mode"], saved["name"], saved["size"]), (201, mode, filename, 13))
            self.assertEqual(receiver.media[saved["media_id"]], (filename, 13))
            self.assertEqual((saved["source_node_id"], saved["target_node_id"]), (source.node_id, receiver.node_id))
        for changes, status in (({"target_node_id": "local"}, 404), ({"source_node_id": "missing"}, 404),
                                ({"filename": "missing.txt"}, 404), ({"filename": "big.txt"}, 413),
                                ({"filename": "../escape"}, 400), ({"path": "foo"}, 400)):
            self.assertEqual(request(port, "POST", HANDOFF, payload | changes)[0], status)
        self.assertEqual(request(port, "POST", HANDOFF + "?unused=1", payload)[0], 400)
        self.assertEqual(request(port, "POST", HANDOFF, payload, auth=False)[0], 401)
        for action in ("read", "handoff"):
            self.assertEqual(request(port, "POST", f"/api/nodes/{source.node_id}/drop/{action}", {"filename": filename})[0], 404)

    def test_drop_enabled_source_by_node_type(self):
        hub, port = self.stub_hub()
        expected = reply({"media_id": "id", "name": "file.txt", "size": 0, "mime": "text/plain"}, 201)
        remote = Mock(spec=RemoteNode, peer={"drop_enabled": True}, drop_enabled=False, request=Mock(return_value=expected))
        hub.remote["remote"] = remote
        embedded = EmbeddedNode(SimpleNamespace(node_id="local", name="Local", drop_enabled=False, close=Mock(),
                                                request=Mock(return_value=expected)))
        fallback = SimpleNamespace(request=Mock(return_value=expected), close=Mock())

        def same(node_id):
            return request(port, "POST", HANDOFF, dict(source_node_id=node_id, target_node_id=node_id, filename="file.txt"))[0]

        self.assertEqual(same("local"), 403)  # UnavailableNode
        self.assertEqual(same("remote"), 403)
        remote.request.assert_not_called()
        remote.drop_enabled = True
        self.assertEqual(same("remote"), 201)
        hub.local = embedded
        embedded.drop_enabled = True  # Only app.drop_enabled counts.
        self.assertEqual(same("local"), 403)
        embedded.app.request.assert_not_called()
        embedded.app.drop_enabled = True
        self.assertEqual(same("local"), 201)
        hub.local = fallback
        self.assertEqual(same("local"), 403)
        fallback.request.assert_not_called()
        fallback.drop_enabled = True
        self.assertEqual(same("local"), 201)

    def test_relay_rejects_mismatched_filename_or_mime_before_upload(self):
        hub, port = self.stub_hub()
        source = Mock(spec=RemoteNode, drop_enabled=True)
        target = Mock(spec=RemoteNode, drop_enabled=False)
        hub.remote.update(source=source, target=target)
        expected = {"Content-Type": "application/octet-stream", "X-HyperADE-Media-Name": "ok.txt",
                    "X-HyperADE-Media-Mime": "text/plain"}
        payload = dict(source_node_id="source", target_node_id="target", filename="ok.txt")
        for field, value in (("X-HyperADE-Media-Name", "different.txt"), ("X-HyperADE-Media-Name", "%FF"),
                             ("X-HyperADE-Media-Mime", "text/plain\r\nSet-Cookie: x"), ("Content-Type", "text/html")):
            source.request.return_value = 200, expected | {field: value}, b"secret"
            status, _, data = request(port, "POST", HANDOFF, payload)
            self.assertEqual((status, decode_json(data)), (502, {"error": "invalid_node_response"}))
            target.request.assert_not_called()
        source.request.return_value = reply({"error": "not_found", "private": "do not expose"}, 404)
        status, _, data = request(port, "POST", HANDOFF, payload)
        self.assertEqual((status, decode_json(data)), (404, {"error": "not_found"}))
        target.request.assert_not_called()
        source.request.return_value = 200, expected, b"verified"
        target.request.return_value = reply({"media_id": "media123", "name": "ok.txt", "size": 8}, 201)
        self.assertEqual(request(port, "POST", HANDOFF, payload)[0], 201)
        target.request.assert_called_once_with("POST", PREFIX + "/media", {
            "Content-Type": "application/octet-stream", "Content-Length": "8", "X-HyperADE-Media-Name": "ok.txt",
        }, b"verified")

    def test_git_gateway_preserves_workspace_id_in_query(self):
        hub, port = self.stub_hub()
        workspace_id = r"C:\Project name\repo #1"
        query = "?" + urlencode({"workspace_id": workspace_id})
        route = "/api/nodes/remote/agents/codex/git/summary"
        remote = Mock(spec=RemoteNode, adapters={"codex": "codex"})
        remote.request.return_value = reply({"workspace_id": workspace_id})
        hub.remote["remote"] = remote
        status, _, raw = request(port, "GET", route + query)
        self.assertEqual((status, decode_json(raw)), (200, {"workspace_id": workspace_id}))
        remote.request.assert_called_once_with("GET", PREFIX + "/agents/codex/git/summary" + query, {}, None)
        self.assertEqual(request(port, "POST", route + query, b"")[0], 404)

    def test_cross_node_relay_uses_real_paired_mesh_in_both_directions(self):
        # Use disposable loopback nodes with the production handshake and MAC checks.
        loopback = ("127.0.0.0/8",)
        for target in ("hyperade_hub_gateway.gateway.TAILNET", "hyperade_hub_gateway.remote.TAILNET",
                       "hyperade_mesh_auth.pairing._TAILNET"):
            self.stack.enter_context(patch(target, loopback))
        discovery = lambda _: {"self": {"tailscale_ip": "127.0.0.1"}, "peers": []}
        hub, port = self.hub(local_node=UnavailableNode(), discover=discovery)
        apps = []
        for name in ("source", "target"):
            app = NodeApp(name, data_dir=self.root / name, drop_dir=self.root / name / "drop", adapters={},
                          allowed_cidrs=loopback)
            self.stack.callback(app.close)
            apps.append(app)
            server = self.stack.enter_context(running(NodeServer(app, port=0)))
            peer = dict(tailscale_ip="127.0.0.1", port=server.server_port, code=app.issue_pairing_code().code)
            self.assertEqual(request(port, "POST", "/api/mesh/pair", peer)[0], 201)
            hub.remote[name].refresh_adapters()
            self.assertEqual(request(server.server_port, "POST", PREFIX + "/drop/read", {"filename": "file.txt"},
                                     auth=False)[0], 401)
            self.assertEqual(request(server.server_port, "POST", PREFIX + "/media", b"data", {
                "Content-Type": "application/octet-stream", "X-HyperADE-Media-Name": "file.txt"}, auth=False)[0], 401)
        filename, raw = "报告 1.txt", b"source bytes through mesh\x00"
        for source, target in (apps, reversed(apps)):
            (source.drop_dir / filename).write_bytes(raw)
            status, headers, data = request(port, "POST", HANDOFF, dict(source_node_id=source.node_id,
                                                                     target_node_id=target.node_id, filename=filename))
            saved = decode_json(data)
            self.assertEqual(status, 201, data)
            self.assertEqual(saved, dict(mode="remote_relay", name=filename, mime="text/plain", size=len(raw),
                                         source_node_id=source.node_id, target_node_id=target.node_id,
                                         media_id=saved["media_id"]))
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertEqual((target.data_dir / "media" / saved["media_id"] / filename).read_bytes(), raw)
            self.assertTrue(hub.remote[source.node_id].sid)
            self.assertTrue(hub.remote[target.node_id].sid)
        status, _, data = request(port, "POST", HANDOFF, dict(source_node_id="source", target_node_id="source",
                                                             filename=filename))
        self.assertEqual((status, decode_json(data)["mode"]), (201, "local_stage"))

    def test_relay_authenticates_read_and_media_post_over_loopback(self):
        hub, port = self.stub_hub()
        name, data = "Test 报告.txt", b"opaque signed bytes\x00"
        headers = {"Content-Type": "application/octet-stream", "X-HyperADE-Media-Mime": "text/plain",
                   "X-HyperADE-Media-Name": quote(name, safe="")}
        read = Mock(return_value=(200, headers, data))
        save = Mock(return_value={"media_id": "upload-123", "name": name, "size": len(data)})

        source = self.signed_node(hub, "source", drop_handoff=read)
        target = self.signed_node(hub, "target", save_media=save)
        for peer in (source, target):
            hub.remote[peer["id"]] = RemoteNode(peer, hub.local_id, hub.seed)
            hub.remote[peer["id"]].refresh_adapters()
        source_port, target_port = source["port"], target["port"]
        self.assertEqual(request(source_port, "POST", PREFIX + "/drop/read", {"filename": name}, auth=False)[0], 401)
        self.assertEqual(request(target_port, "POST", PREFIX + "/media", data, headers, auth=False)[0], 401)
        read.assert_not_called()
        save.assert_not_called()
        status, _, raw = request(port, "POST", HANDOFF, dict(source_node_id="source", target_node_id="target", filename=name))
        self.assertEqual((status, decode_json(raw)["media_id"]), (201, "upload-123"))
        read.assert_called_once_with(name, read=True)
        save.assert_called_once_with(name, data)
        self.assertTrue(all(node.sid for node in hub.remote.values()))

    @patch("hyperade_hub_gateway.notify._save")
    def test_notify_checks_signed_peer_outbox_and_redacts_credentials_in_names(self, _save):
        transport = Mock()
        hub, port = self.stub_hub(notify_transport=transport)
        sid = "b" * 32
        grants = [dict(share_id=sid, name="ticket=" + TOKEN + ".txt", source="outbox", size=4, expires_at=time.time() + 60)]
        peer = self.signed_node(hub, "source", outbox=SimpleNamespace(items=lambda: grants), drop_enabled=True)
        client = hub.remote["source"] = RemoteNode(peer, hub.local_id, hub.seed)
        client.refresh_adapters()
        store = hub.notify_store
        store.update({"enabled": True, "add_channel": {"type": "webhook", "url": "https://example.test"}})
        path = f"/api/nodes/source/drop/outbox/{sid}/notify"
        self.assertEqual(request(port, "POST", path.replace("source", "local"))[0], 404)
        self.assertEqual(request(port, "POST", path)[0], 202)
        grants.clear()
        self.assertEqual(request(port, "POST", path)[0], 404)
        self.assertTrue(store._state[1].flush())
        transport.assert_called_once()
        body = decode_json(transport.call_args.args[0].body)
        self.assertEqual(body["body"], f"[redacted] (4 B)\n/api/nodes/source/drop/download/{sid}")

    @patch("hyperade_hub_gateway.notify._save")
    def test_notify_routes_redaction_no_side_effects_in_demo(self, _save):
        transport = Mock()
        hub, port = self.stub_hub(notify_transport=transport)
        secret = "https://example.test/private?key=private-secret"
        channel = {"label": "Primary", "type": "webhook", "url": secret, "headers": {"X-Private": "header-secret"}}
        self.assertEqual(request(port, "POST", TEST_SEND)[0], 400)
        status, headers, raw = request(port, "POST", NOTIFY, {"add_channel": channel, "enabled": True})
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        saved = decode_json(raw)["channels"][0]
        self.assertEqual(saved["config"], {"type": "webhook", "url": "***", "headers": "***"})
        self.assertNotIn(b"header-secret", raw)
        self.assertNotIn(secret.encode(), raw)
        self.assertEqual(request(port, "GET", NOTIFY, auth=False)[0], 401)
        self.assertEqual(request(port, "POST", TEST_SEND, {"channel_id": "unknown"})[0], 404)
        self.assertEqual(request(port, "POST", TEST_SEND, {"channel_id": None})[0], 400)
        self.assertEqual(request(port, "POST", TEST_SEND, {"extra": "value"})[0], 400)
        status, _, raw = request(port, "POST", TEST_SEND, {"channel_id": saved["id"]})
        self.assertEqual((status, decode_json(raw)), (200, {"ok": True, "sent": 1, "failed": 0}))
        self.assertEqual(transport.call_args.args[0].url, secret)
        hub.toggle_demo(True)
        for route in (NOTIFY, TEST_SEND):
            status, _, raw = request(port, "POST", route, {})
            self.assertEqual((status, decode_json(raw)), (409, {"error": "notify_disabled_in_demo"}))
        self.assertEqual(request(port, "GET", NOTIFY)[0], 200)
        event = {"type": "turn.completed", "node_id": "local", "seq": 1, "ts": utc_now()}
        hub._publish(event, demo=True)
        hub._publish(event, demo=False)
        self.assertEqual(hub.notify_store.public_config()["stats"]["enqueued"], 0)
        transport.assert_called_once()

    def test_mobile_qr_explicit_demo_and_no_ticket(self):
        discover = Mock(side_effect=AssertionError("Demo should not discover anything"))
        _, port = self.hub(demo=True, discover=discover)
        for query, host, urlhost in (("", "127.0.0.1", "127.0.0.1"),
                                     ("?host=192.168.10.2", "192.168.10.2", "192.168.10.2"),
                                     ("?host=" + quote("[fd7a:115c:a1e0::2]", safe=""),
                                      "[fd7a:115c:a1e0::2]", "[fd7a:115c:a1e0::2]")):
            status, _, raw = request(port, "GET", QR + query)
            row = decode_json(raw)
            self.assertEqual((status, row["url"], row["host"], row["port"], row["bound_host"], row["demo_mode"]),
                             (200, f"http://{urlhost}:{port}/", host, port, "127.0.0.1", True))
            self.assertIn("<svg", row["svg"])
            self.assertNotIn("?ticket=", str(row))
            self.assertTrue(any("Demo" in warning for warning in row["warnings"]))
            if query:
                self.assertTrue(any("Loopback listener" in warning for warning in row["warnings"]))
            else:
                self.assertTrue(any("Loopback target" in warning for warning in row["warnings"]))
        for query in ("?host=8.8.8.8", "?host=0.0.0.0", "?host=example.test", "?host=", "?ticket=do-not-use",
                      "?host=127.0.0.1&host=127.0.0.2", "?host=127.0.0.1&other=1"):
            self.assertEqual(request(port, "GET", QR + query)[0], 400, query)
        self.assertEqual(request(port, "GET", QR, auth=False)[0], 401)
        discover.assert_not_called()

    def test_mobile_qr_live_discovery_bound_fallback_and_ingress_warnings(self):
        discover = Mock(return_value={"self": {"tailscale_ip": "100.64.0.3"}, "peers": []})
        hub, port = self.stub_hub(discover=discover)
        self.assertEqual(decode_json(request(port, "GET", QR)[2])["host"], "100.64.0.3")
        self.assertEqual(decode_json(request(port, "GET", QR)[2])["host"], "100.64.0.3")
        discover.assert_called_once()
        hub.local_ip = "127.0.0.1"
        discover.return_value = {"self": None, "peers": []}
        hub.bound_host = "192.168.1.3"
        hub.ingress = "cloudflare-access"
        row = decode_json(request(port, "GET", QR)[2])
        self.assertEqual(row["host"], "192.168.1.3")
        self.assertFalse(row["reachable_from_phone"])
        self.assertFalse(any("target address" in warning for warning in row["warnings"]))
        self.assertTrue(any("Cloudflare Access" in warning for warning in row["warnings"]))
        hub.bound_host = "8.8.8.8"
        row = decode_json(request(port, "GET", QR)[2])
        self.assertEqual((row["host"], row["bound_host"]), ("127.0.0.1", "8.8.8.8"))
        self.assertTrue(any("outside private/Tailscale" in warning for warning in row["warnings"]))

    def test_mobile_qr_concrete_listener_beats_discovery_and_warns_on_explicit_mismatch(self):
        discover = Mock(return_value={"self": {"tailscale_ip": "100.64.0.3"}, "peers": []})
        hub, port = self.stub_hub(discover=discover)
        hub.bound_host = "192.168.1.3"
        for cached in ("127.0.0.1", "100.64.0.3"):
            hub.local_ip = cached
            row = decode_json(request(port, "GET", QR)[2])
            self.assertEqual(row["url"], f"http://192.168.1.3:{port}/")
        discover.assert_not_called()
        for host in ("100.64.0.3", "127.0.0.1"):
            row = decode_json(request(port, "GET", QR + "?host=" + host)[2])
            self.assertTrue(any(f"bound specifically to 192.168.1.3 and will not listen on {host}" in w
                                for w in row["warnings"]))
        row = decode_json(request(port, "GET", QR + "?host=192.168.1.3")[2])
        self.assertFalse(any("bound specifically" in w for w in row["warnings"]))
        hub.bound_host = "8.8.8.8"
        row = decode_json(request(port, "GET", QR)[2])
        self.assertEqual(row["host"], "127.0.0.1")
        self.assertTrue(any("outside private/Tailscale" in w for w in row["warnings"]))
        discover.assert_not_called()
        hub.bound_host, hub.local_ip = "::", "127.0.0.1"
        self.assertEqual(decode_json(request(port, "GET", QR)[2])["host"], "100.64.0.3")
        discover.assert_called_once()

    def test_hub_restart_keeps_sse_replay_but_notifies_only_live_events(self):
        transport = Mock()
        hub, _ = self.stub_hub(notify_transport=transport)
        with patch("hyperade_hub_gateway.notify._save"):
            hub.notify_store.update({"enabled": True, "channels": [{"type": "webhook", "url": "https://example.test"}]})
        old = (hub._started_at - timedelta(seconds=2)).replace(microsecond=0).isoformat().replace("+00:00", "Z")

        def buffered_then_live(since):
            self.assertEqual(since, 0)
            for seq, stamp, title in ((1, old, "old notification"), (2, "invalid", "invalid timestamp"),
                                      (3, utc_now(), "live notification")):
                yield dict(type="turn.completed", seq=seq, ts=stamp, adapter_id="codex", payload={"title": title})
            hub.closed.set()

        hub._pump("local", buffered_then_live)
        stream = hub.log.read(0, Event())
        self.assertEqual([decode_json(next(stream).partition(b"data: ")[2])["seq"] for _ in range(3)], [1, 2, 3])
        self.assertTrue(hub.notify_store._state[1].flush())
        transport.assert_called_once()
        self.assertEqual(decode_json(transport.call_args.args[0].body)["title"], "live notification")

    def test_signed_remote_sse_notifies_online_offline_but_not_failed_connect_or_unpair(self):
        deliveries = Queue()
        hub, _ = self.stub_hub(notify_transport=lambda request, **_: deliveries.put(decode_json(request.body)))
        with patch("hyperade_hub_gateway.notify._save"):
            hub.notify_store.update({"enabled": True, "events": ["node.online", "node.offline"], "min_interval": 0,
                                     "channels": [{"type": "webhook", "url": "https://example.test"}]})
        failed, ready, disconnect, finish = Event(), Event(), Event(), Event()

        def frame_source(*_, **__):
            if not ready.is_set():
                failed.set()
                raise AdapterError(503, "closing", "Fixture unavailable")
            stop = finish if disconnect.is_set() else disconnect

            def frames():
                yield None
                stop.wait(10)

            return frames()

        def revoke_peer(*_, **__):
            finish.set()
            return {"revoked": True}

        peer = self.signed_node(hub, "desk", events=SimpleNamespace(frames=frame_source),
                                revoke_peer=revoke_peer)
        self.stack.callback(finish.set)
        self.stack.callback(disconnect.set)
        hub._connect(peer)
        client = hub.remote["desk"]
        self.assertTrue(failed.wait(3))
        self.assertEqual(hub.notify_store.public_config()["stats"]["enqueued"], 0)
        ready.set()
        online = deliveries.get(timeout=3)
        self.assertEqual((online["event_type"], online["title"], online["node_id"], online["adapter_id"]),
                         ("node.online", "Node online", "desk", "system"))
        self.assertTrue(online["timestamp"].endswith("Z"))
        self.assertTrue(client.connected)
        disconnect.set()
        offline = deliveries.get(timeout=3)
        self.assertEqual((offline["event_type"], offline["title"], offline["severity"]),
                         ("node.offline", "Node offline", "warning"))
        self.assertEqual(deliveries.get(timeout=3)["event_type"], "node.online")
        with patch.object(hub, "_save_registry"):
            self.assertEqual(hub.unpair_node("desk")[0], 200)
        self.assertTrue(finish.is_set())
        client.pump.join(2)
        self.assertFalse(client.pump.is_alive())
        self.assertTrue(hub.notify_store._state[1].flush())
        self.assertTrue(deliveries.empty())

    def test_live_events_enqueue_without_waiting_for_delivery(self):
        entered, release = Event(), Event()

        def blocking_transport(*_, **__):
            entered.set()
            release.wait(5)

        hub, _ = self.stub_hub(notify_transport=blocking_transport)
        self.stack.callback(release.set)
        with patch("hyperade_hub_gateway.notify._save"):
            hub.notify_store.update({"enabled": True, "events": ["node.online"],
                                     "channels": [{"type": "ntfy", "server_url": "https://example.test", "topic": "test"}]})
        hub._publish({"type": "turn.completed", "node_id": "local", "seq": 1, "ts": utc_now()}, demo=False)
        self.assertEqual(hub.notify_store.public_config()["stats"]["enqueued"], 0)
        hub._publish({"type": "node.online", "node_id": "local", "seq": 2, "ts": utc_now()}, demo=False)
        self.assertTrue(entered.wait(2))
        self.assertTrue(hub.notify_store.public_config()["stats"]["active"])
        self.assertEqual(hub.notify_store.public_config()["stats"]["enqueued"], 1)
        release.set()


class RemoteResponseTests(unittest.TestCase):
    def setUp(self):
        self.node = RemoteNode.__new__(RemoteNode)
        self.node.peer, self.node.node_id = {"id": "source"}, "hub"

    def response(self, headers, body=b"test", *, size=4, status=200):
        message = Message()
        for key, value in headers:
            message[key] = value
        result = SimpleNamespace(status=status, headers=message, length=size, read=Mock(return_value=body))
        self.node._signed = Mock(side_effect=lambda *_args, **_kwargs: nullcontext(result))
        return result

    def test_remote_drop_read_only_returns_valid_bounded_octets_and_safe_headers(self):
        name = quote("报告.txt", safe="")
        headers = [("Content-Type", "application/octet-stream"), ("X-HyperADE-Media-Name", name),
                   ("X-HyperADE-Media-Mime", "text/plain")]
        response = self.response(headers + [("Content-Encoding", "identity"), ("Set-Cookie", "evil=1")])
        status, safe, raw = self.node.request("POST", PREFIX + "/drop/read", {}, b"{}")
        self.assertEqual((status, safe["X-HyperADE-Media-Name"], safe["Cache-Control"], raw), (200, name, "no-store", b"test"))
        self.assertNotIn("Set-Cookie", safe)
        response.read.assert_called_once_with(MEDIA_LIMIT + 1)
        for invalid in (headers + [("Content-Encoding", "gzip")], headers + [("Content-Type", "text/html")],
                        headers + [("X-HyperADE-Media-Name", "other.txt")], headers[:1],
                        [headers[0], ("X-HyperADE-Media-Name", "..%2Fprivate"), headers[2]],
                        [headers[0], headers[1], ("X-HyperADE-Media-Mime", "text/plain\r\nSet-Cookie: injected")]):
            response = self.response(invalid)
            with self.assertRaises(ValueError):
                self.node.request("POST", PREFIX + "/drop/read", {}, b"{}")
            response.read.assert_not_called()
        response = self.response(headers, size=MEDIA_LIMIT + 1)
        with self.assertRaises(ValueError):
            self.node.request("POST", PREFIX + "/drop/read", {}, b"{}")
        response.read.assert_not_called()
        self.response(headers, size=5)
        with self.assertRaises(ValueError):
            self.node.request("POST", PREFIX + "/drop/read", {}, b"{}")

    def test_remote_git_failure_is_public_but_not_internal_message(self):
        data = b'{"error":"git_read_failed","message":"private path"}'
        self.response([("Content-Type", "application/json")], data, size=len(data), status=500)
        target = PREFIX + "/agents/codex/git/summary?" + urlencode({"workspace_id": r"C:\Repo name"})
        status, _, raw = self.node.request("GET", target, {}, None)
        self.assertEqual((status, decode_json(raw)), (500, {"error": "git_read_failed"}))
        self.assertEqual(self.node._signed.call_args.args[1], target)


class NotifyStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.transport = Mock()
        self.store = NotifyStore(self.root, transport=self.transport)
        self.addCleanup(self.store.close)

    @patch("hyperade_hub_gateway.notify._save")
    def test_drop_share_redacts_credentials_in_outgoing_bodies(self, _save):
        self.store.update({"enabled": True, "min_interval": 0,
                           "add_channel": {"type": "webhook", "url": "https://example.test"}})
        keys = ("api_key=", "password=", "secret=", "device_key=", "API-Key %3D", "client_secret =",
                "access_token=", "ticket=", "Authorization=", "Bearer ", "session_id=", "pwd=",
                "Authorization%3ABearer%20", "api%5Fkey+%3D", "password%20=")
        for i, key in enumerate(keys):
            self.store.notify_drop_share("local", f"{i:032x}", f"report-{key}private-value.txt", 7)
        self.assertTrue(self.store._state[1].flush())
        self.assertEqual(self.transport.call_count, len(keys))
        for i, call in enumerate(self.transport.call_args_list):
            raw = call.args[0].body
            self.assertNotIn(b"private-value", raw)
            self.assertEqual(decode_json(raw)["body"], f"[redacted] (7 B)\n/api/nodes/local/drop/download/{i:032x}")

    def test_persistence_redaction_partial_edit_and_atomic_failure(self):
        channels = [dict(label="Phone", config=dict(type="bark", server_url="http://100.64.0.1", allow_http=True,
                                                   device_key="device-private", url="https://example.test/callback")),
                    dict(type="telegram", bot_token="123:token-private", chat_id="chat-private"),
                    dict(type="webhook", url="https://example.test/secret", headers={"Authorization": "auth-private"},
                         secret="sign-private")]
        self.assertFalse(self.store.public_config()["enabled"])
        public = self.store.update({"channels": channels})
        ids = [row["id"] for row in public["channels"]]
        for key in ids:
            self.assertRegex(key, r"^ch-[0-9a-f]{12}$")
        for hidden in ("100.64.0.1", "example.test", "device-private", "token-private", "chat-private", "auth-private",
                       "sign-private", "Authorization"):
            self.assertNotIn(hidden, str(public))
        path = self.root / "notify.json"
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        before = path.read_bytes()
        with patch("hyperade_hub_gateway.notify.os.replace", side_effect=OSError("atomic rename failed")):
            with self.assertRaises(OSError):
                self.store.update({"min_interval": 45})
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [path])
        self.assertEqual(self.store.public_config(), public)
        result = self.store.update({"events": ["node.offline"], "min_interval": 0, "dedup_ttl": 3600})
        self.assertEqual([c["id"] for c in result["channels"]], ids)
        reopened = NotifyStore(self.root, transport=self.transport)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.public_config(), result)
        self.assertEqual(reopened.test_send(ids[0]), {"ok": True, "sent": 1, "failed": 0})
        self.assertEqual(self.transport.call_args.args[0].url, "http://100.64.0.1/push")
        self.transport.side_effect = [NotifyDeliveryError("private diagnostic"), None, OSError("another private URL")]
        self.assertEqual(reopened.test_send(), {"ok": False, "sent": 1, "failed": 2})
        with self.assertRaises(AdapterError) as error:
            reopened.update({"remove_channel_id": "unknown"})
        self.assertEqual(error.exception.status, 404)
        result = reopened.update({"remove_channel_id": ids[0], "add_channel": dict(type="ntfy", allow_http=True,
                                                                                 server_url="http://localhost", topic="test")})
        self.assertEqual([row["id"] for row in result["channels"][:2]], ids[1:])

    def test_rejects_disallowed_destinations_and_bounds_without_writing(self):
        for endpoint in ("http://example.test", "http://8.8.8.8", "https://169.254.169.254", "https://224.0.0.1",
                         "https://0.0.0.0", "https://[::ffff:127.0.0.1]", "file:///tmp/test", "https://user@host.test"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                self.store.update({"add_channel": dict(type="webhook", url=endpoint, allow_http=True)})
        channel = dict(type="webhook", url="https://example.test")
        for settings in ({"enabled": 1}, {"events": ["turn.started"]}, {"events": "node.online"}, {"dedup_ttl": float("nan")},
                         {"min_interval": 3601}, {"min_interval": True}, {"dedup_ttl": -1}, {"channels": [channel] * 17},
                         {"add_channel": channel | {"label": "A\nB"}}, {"add_channel": channel | {"label": "x" * 41}},
                         {"add_channel": channel | {"headers": {"Host": "host.test"}}},
                         {"add_channel": channel | {"headers": {"X-Oversize": "x" * NOTIFY_LIMIT}}}):
            with self.subTest(fields=list(settings)), self.assertRaises(ValueError):
                self.store.update(settings)
        self.assertFalse((self.root / "notify.json").exists())
        self.transport.assert_not_called()

    @patch("hyperade_hub_gateway.notify._save")
    def test_rebuild_and_close_dispatchers_only_for_valid_updates(self, _save):
        self.store.update({"enabled": True, "add_channel": {"type": "webhook", "url": "https://example.test"}})
        first = self.store._state[1]
        self.store.dispatch_event({"type": "turn.completed", "seq": 2})
        self.assertTrue(first.flush())
        self.assertEqual(self.store.public_config()["stats"]["sent"], 1)
        with self.assertRaises(ValueError):
            self.store.update({"events": ["invalid"]})
        self.assertFalse(first.stats()["closed"])
        self.store.update({"min_interval": 4})
        second = self.store._state[1]
        self.assertTrue(first.stats()["closed"])
        self.assertIsNot(first, second)
        self.store.close()
        self.assertTrue(second.stats()["closed"])
        self.store.dispatch_event({"type": "turn.completed", "seq": 3})
        self.transport.assert_called_once()

    @patch("hyperade_hub_gateway.notify._save")
    def test_revoking_channels_or_closing_cancels_queued_sends(self, _save):
        primary = {"type": "webhook", "url": "https://example.test/primary"}
        secondary = {"type": "webhook", "url": "https://example.test/secondary"}
        for mode in ("disable", "remove", "replace", "close"):
            with self.subTest(mode=mode), ThreadPoolExecutor(max_workers=1) as executor:
                entered, release = Event(), Event()
                sent = []

                def slow(request, **_):
                    sent.append(request.url)
                    entered.set()
                    release.wait(5)

                store = NotifyStore(self.root / mode, transport=slow)
                self.addCleanup(store.close)
                cfg = store.update({"enabled": True, "min_interval": 0, "channels": [primary, secondary]})
                worker = store._state[1]
                store.dispatch_event({"type": "turn.completed", "seq": 1})
                try:
                    self.assertTrue(entered.wait(2))
                    store.dispatch_event({"type": "turn.completed", "seq": 2})
                    self.assertEqual(worker.stats()["queued"], 1)
                    patches = {"disable": {"enabled": False}, "remove": {"remove_channel_id": cfg["channels"][0]["id"]},
                               "replace": {"channels": [secondary]}}
                    done = executor.submit(store.close) if mode == "close" else executor.submit(store.update, patches[mode])
                    with worker._cv:
                        self.assertTrue(worker._cv.wait_for(lambda: worker.stats()["closed"], timeout=2))
                        self.assertEqual(worker.stats()["queued"], 0)
                finally:
                    release.set()
                done.result(timeout=3)
                self.assertTrue(worker.flush())
                self.assertEqual(sent, [primary["url"]])


class RuntimeWiringTests(unittest.TestCase):
    def test_manual_entrypoints_include_all_required_runtime_packages(self):
        def read(path):
            return (ROOT / path).read_text(encoding="utf-8-sig")

        node_dx = {"git-diff", "git-ops", "ops-dx"}
        all_dx = node_dx | {"notify", "qr-svg", "ephemeral-worker", "state-store"}
        quoted = r"[\"']([a-z0-9/-]+)[\"']"
        desktop = "packages/desktop-shell-win/Backend.cs"
        ps = "examples/quickstart-single-node/start-demo.ps1"
        sh = "examples/quickstart-single-node/start-demo.sh"
        for path, roots, required in (
            (desktop, re.findall(quoted, read(desktop).split("string[] roots = [", 1)[1].split("];", 1)[0]), all_dx),
            (ps, re.findall(quoted, read(ps).split("$paths = @(", 1)[1].split(")", 1)[0]), all_dx),
            (sh, re.findall(r"\$packages/([a-z0-9/-]+)", "\n".join(line for line in read(sh).splitlines()
                                                                   if "PYTHONPATH=" in line)), all_dx),
            *((path, re.findall(r"packages/([a-z0-9/-]+)", read(path).split("```", 2)[1].replace("\\", "/")),
               required | {"adapters/acp", "adapters/agy-acp"})
              for path, required in (("packages/hub-gateway/README.md", all_dx), ("packages/node-agent/README.md", node_dx))),
        ):
            with self.subTest(path=path):
                self.assertFalse(required - set(roots), f"Missing runtime roots: {required - set(roots)}")

    def test_readme_runtime_directories_are_ignored_only_at_repo_root(self):
        git = shutil.which("git")
        if not git:
            self.skipTest("git is not installed")
        samples = [f"{name}/sample.txt" for name in ("data-demo", "data-local", "data-node", "received")]
        checked = subprocess.run([git, "check-ignore", "--no-index", "--", *samples,
                                  *("packages/" + path for path in samples)], cwd=ROOT,
                                 capture_output=True, text=True, check=True)
        self.assertEqual(checked.stdout.splitlines(), samples)

    def test_notification_config_in_custom_data_dir_is_ignored(self):
        git = shutil.which("git")
        if not git:
            self.skipTest("git is not installed")
        sample = "local-state/custom-notify-test/notify.json"
        checked = subprocess.run([git, "check-ignore", "--no-index", "-v", "--", sample], cwd=ROOT,
                                 capture_output=True, text=True, check=True)
        self.assertIn(".gitignore:", checked.stdout)
        self.assertIn(":notify.json\t" + sample, checked.stdout)

    def test_compliance_rejects_forcibly_tracked_notification_config(self):
        main = runpy.run_path(str(ROOT / "scripts/audit_compliance.py"))["main"]
        secret = Path("custom-state/nested/NOTIFY.json")
        stderr = StringIO()
        with patch.dict(main.__globals__, {"git_files": lambda mode, *_: {secret} if mode == "--cached" else set(),
                                           "copyright_assets": lambda: ()}), \
                patch.object(sys, "argv", ["audit_compliance.py"]), redirect_stderr(stderr):
            self.assertEqual(main(), 1)
        self.assertIn(f"{secret}: tracked secret/runtime path", stderr.getvalue())
