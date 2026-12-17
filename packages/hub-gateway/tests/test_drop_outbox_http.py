"""Real browser, embedded and signed Node transports, with isolated synthetic data."""

import hashlib
import http.client
import json
import os
import tempfile
import time
import tracemalloc
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import quote

from hyperade_drop import HEADER_OFFSET, HEADER_SESSION
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode, create_local_node
from hyperade_hub_gateway.remote import PREFIX, RemoteNode, reply
from hyperade_hub_gateway.server import GatewayServer
from hyperade_loopback_auth import HEADER_TOKEN
from hyperade_mesh_auth import format_public_key
from hyperade_node_agent import NodeApp, NodeServer
from test_hub_gateway import TOKEN, directory_link, read_events, request, running

LOCAL = "/api/nodes/local/drop/"
REMOTE = "/api/nodes/peer/drop/"
CLIPS = "/api/drop/clips"


class DropHttpTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.stack.enter_context(patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError))

    def start_hub(self, *, embedded=False):
        local = UnavailableNode()
        if embedded:
            with patch("hyperade_node_agent.app._node_seed", return_value=os.urandom(32)):
                local = create_local_node(self.root, adapters={})
        self.transport = Mock()
        self.hub = Gateway(data_dir=self.root, local_node=local, notify_transport=self.transport)
        self.server = self.stack.enter_context(running(GatewayServer(("127.0.0.1", 0), self.hub, token=TOKEN)))
        self.port = self.server.server_port

    def peer(self):
        app = NodeApp("peer", data_dir=self.root / "peer", adapters={}, private_seed=os.urandom(32))
        app.register_peer(dict(id=self.hub.local_id, name="Hub", public_key=format_public_key(self.hub.public),
                               tailscale_ip="127.0.0.1", port=self.port))
        server = self.stack.enter_context(running(NodeServer(app, port=0)))
        peer = dict(id="peer", name="Peer", public_key=app.public_key, adapters=[],
                    tailscale_ip="127.0.0.1", port=server.server_port)
        client = self.hub.remote["peer"] = RemoteNode(peer, self.hub.local_id, self.hub.seed)
        client.refresh_adapters()
        return app, client

    def api(self, method, path, body=None, status=200, **kwargs):
        code, _, raw = request(self.port, method, path, body, **kwargs)
        self.assertEqual(code, status, (path, raw[:256]))
        return json.loads(raw)

    def test_inbox_write_only_browser_session_grant_and_revoke(self):
        self.start_hub(embedded=True)
        name = "报告 1.txt"
        sid = self.api("POST", LOCAL + "init", dict(name=name, size=7), 201)["session_id"]
        headers = {HEADER_SESSION: sid, HEADER_OFFSET: "0", "Content-Type": "application/octet-stream"}
        self.api("POST", LOCAL + "chunk", b"private", headers=headers)
        self.api("POST", LOCAL + "finish", {"session_id": sid}, 201)
        self.assertTrue((self.root / "outbox").is_dir())
        for path in ("download/" + quote(name), "download/" + "0" * 32, "read", "outbox/" + quote(name)):
            self.api("GET", LOCAL + path, status=404)
        self.api("GET", "/drop/" + quote(name), status=404)
        self.api("POST", LOCAL + "read", {"filename": name}, 404)
        self.assertEqual(self.api("GET", LOCAL + "outbox"), {"items": []})
        url = LOCAL + "outbox/share"
        payload = {"source": "drop", "name": name}
        self.api("POST", url, payload, 401, auth=False)
        for header in ("Forwarded", "X-Forwarded-For", "X-Real-IP", "Via", "CF-Connecting-IP", "X-Tailscale-User"):
            self.api("POST", url, payload, 403, headers={header: "127.0.0.1"})
        for headers in ({"User-Agent": "Mobile"}, {"Sec-CH-UA-Mobile": "?1"}):
            self.api("POST", url, payload, 403, headers=headers)
        ticket = request(self.port, "POST", "/api/browser/ticket")[2].decode()
        cookie = request(self.port, "GET", "/?ticket=" + ticket, auth=False)[1]["Set-Cookie"].split(";")[0]
        cursor = self.hub.log.cursor()
        item = self.api("POST", url, payload, 201, auth=False, headers={"Cookie": cookie})
        self.assertEqual(set(item), {"share_id", "name", "source", "size", "mime",
                                    "created_at", "expires_at", "previewable"})
        self.assertEqual(self.api("GET", LOCAL + "outbox"), {"items": [item]})
        self.assertEqual((item["size"], item["name"], item["previewable"]), (7, name, True))
        sid = item["share_id"]
        download = LOCAL + "download/" + sid
        code, headers, raw = request(self.port, "GET", download)
        self.assertEqual((code, raw), (200, b"private"))
        self.assertEqual(headers["Content-Disposition"], "attachment; filename*=UTF-8''" + quote(name))
        notify = LOCAL + "outbox/" + sid + "/notify"
        with patch("hyperade_hub_gateway.notify._save"):
            self.hub.notify_store.update({"enabled": True, "add_channel": {"type": "webhook", "url": "https://example.test"}})
        self.api("POST", notify, {}, 202)
        self.api("DELETE", LOCAL + "outbox/" + sid)
        self.api("POST", notify, {}, 404)
        self.assertTrue(self.hub.notify_store._state[1].flush())
        self.transport.assert_called_once()
        self.api("GET", download, status=404)
        self.assertTrue((self.root / "drop" / name).exists())
        replay = read_events(self.port, f"/api/events?since={cursor}", 2)
        self.assertEqual([row["type"] for row in replay], ["drop.outbox_updated"] * 2)
        self.assertTrue(all("thread_id" not in row and row["node_id"] == "local" for row in replay))

    def notify_fixture(self):
        self.start_hub()
        self.stack.enter_context(patch("hyperade_hub_gateway.notify._save"))
        item = dict(share_id="a" * 32, name="报告 👩‍💻.txt", size=7, source="drop", expires_at=time.time() + 60)
        self.hub.local.drop_enabled = True
        self.hub.local.request = Mock(return_value=reply({"items": [item]}))
        return item

    def test_notify_uses_only_grant_metadata_and_enabled_channels(self):
        item = self.notify_fixture()
        sid = item["share_id"]
        url = LOCAL + "outbox/" + sid + "/notify"
        self.assertEqual(self.api("POST", url, {}, 409)["error"], "notify_no_channels")
        channels = [{"type": "webhook", "url": "https://example.test/hook?key=channel-secret"},
                    {"type": "ntfy", "server_url": "https://example.test", "topic": "phone"}]
        store = self.hub.notify_store
        store.update({"channels": channels})
        self.assertEqual(self.api("POST", url, {}, 409)["error"], "notify_disabled")
        self.transport.assert_not_called()
        store.update({"enabled": True, "events": []})
        with patch.object(store._state[1], "enqueue", return_value=False):
            self.assertEqual(self.api("POST", url, {}, 503)["error"], "notify_unavailable")
        ticket = request(self.port, "POST", "/api/browser/ticket")[2].decode()
        cookie = request(self.port, "GET", "/?ticket=" + ticket, auth=False)[1]["Set-Cookie"].split(";")[0]
        headers = {"Cookie": cookie, "Referer": "http://localhost/?ticket=" + ticket}
        self.assertEqual(self.api("POST", url, {}, 202, auth=False, headers=headers), {"queued": True})
        self.assertTrue(store._state[1].flush())
        webhook, ntfy = [call.args[0].body.decode() for call in self.transport.call_args_list]
        self.hub.local.request.assert_called_with("GET", PREFIX + "/drop/outbox", {}, None)
        summary = f"{item['name']} (7 B)\n{LOCAL}download/{sid}"
        self.assertEqual(json.loads(webhook)["body"], summary)
        self.assertEqual(ntfy, summary)
        for value in (ticket, cookie.split("=")[1], TOKEN, "private", "ticket", "token", "channel-secret", "http:"):
            self.assertNotIn(value, webhook + ntfy)

    def test_notify_rejects_untrusted_requests_and_stale_grants(self):
        item = self.notify_fixture()
        self.hub.notify_store.update({"enabled": True, "add_channel": {"type": "webhook", "url": "https://example.test"}})
        url = LOCAL + "outbox/" + item["share_id"] + "/notify"
        self.api("POST", url, {}, 401, auth=False)
        for headers in ({"User-Agent": "Mobile"}, {"Sec-CH-UA-Mobile": "?1"}, {"X-Forwarded-For": "127.0.0.1"}):
            self.api("POST", url, {}, 403, headers=headers)
        verifier = Mock(clock=time.time, verify_exp=Mock(return_value=time.time() + 60))
        tunnel = self.stack.enter_context(running(self.server.tunnel_listener(0, "mobile.example.test", verifier)))
        headers = {"Host": "mobile.example.test", "Cf-Access-Jwt-Assertion": "fixture"}
        self.assertEqual(request(tunnel.server_port, "POST", url, {}, headers, auth=False)[0], 403)
        with (patch.object(self.server, "borrowed", True),
              patch("hyperade_protocol.listeners.tailnet_ipv4", return_value="100.64.0.1"),
              patch("hyperade_hub_gateway.server.tailnet_ipv4", return_value="100.64.0.1")):
            self.api("POST", url, {}, 403)
        self.api("GET", url, status=405)
        self.api("POST", url + "?ticket=unsafe", {}, 400)
        for key in ("name", "body", "url", "channel_id"):
            self.api("POST", url, {key: "unsafe"}, 400)
        self.api("POST", LOCAL + "outbox/note/notify", {}, 404)
        self.hub.local.request.assert_not_called()
        self.api("POST", LOCAL + "outbox/" + "0" * 32 + "/notify", {}, 404)
        with patch("hyperade_hub_gateway.gateway.time", return_value=item["expires_at"]):
            self.api("POST", url, {}, 404)
        self.hub.local.request.return_value = reply({"items": []})
        self.api("POST", url, {}, 404)
        self.hub.local.request.return_value = reply({"items": [item | {"name": "../private"}]})
        self.api("POST", url, {}, 502)
        self.hub.toggle_demo(True)
        self.assertEqual(self.api("POST", url, {}, 403)["error"], "outbox_disabled_in_demo")
        self.assertEqual(self.hub.notify_store.public_config()["stats"]["enqueued"], 0)
        self.transport.assert_not_called()

    def test_tunnel_and_borrowed_listener_cannot_share_inbox(self):
        self.start_hub(embedded=True)
        (self.root / "drop" / "note").write_bytes(b"local")
        payload = dict(source="drop", name="note")
        url = LOCAL + "outbox/share"
        verifier = Mock(clock=time.time, verify_exp=Mock(return_value=time.time() + 60))
        tunnel = self.stack.enter_context(running(self.server.tunnel_listener(0, "mobile.example.test", verifier)))
        headers = {"Host": "mobile.example.test", "Cf-Access-Jwt-Assertion": "fixture"}
        self.assertEqual(request(tunnel.server_port, "GET", LOCAL + "outbox", headers=headers, auth=False)[0], 200)
        self.assertEqual(request(tunnel.server_port, "POST", url, payload, headers, auth=False)[0], 403)
        # Model a secondary interface without binding a real tailnet address.
        with (patch.object(self.server, "borrowed", True),
              patch("hyperade_protocol.listeners.tailnet_ipv4", return_value="100.64.0.1"),
              patch("hyperade_hub_gateway.server.tailnet_ipv4", return_value="100.64.0.1")):
            self.api("GET", LOCAL + "outbox")
            self.api("POST", url, payload, 403)
        self.assertEqual(self.api("GET", LOCAL + "outbox")["items"], [])

    def test_damaged_index_isolated_from_embedded_node_startup_and_uploads(self):
        index = self.root / "outbox" / "index.json"
        index.parent.mkdir()
        index.write_bytes(b"{")
        self.start_hub(embedded=True)
        self.api("GET", LOCAL + "outbox", status=503)
        self.api("GET", LOCAL + "download/" + "0" * 32, status=503)
        item = self.api("POST", LOCAL + "init", dict(name="note.txt", size=1), 201)
        self.api("POST", LOCAL + "cancel", {"session_id": item["session_id"]})
        self.assertEqual(index.read_bytes(), b"{")

    def test_revoke_reports_cleanup_failure_without_restoring_access(self):
        self.start_hub(embedded=True)
        path = self.root / "outbox" / "locked.txt"
        path.write_bytes(b"original")
        item = self.api("POST", LOCAL + "outbox/share", dict(source="outbox", name=path.name), 201)
        with patch("hyperade_drop.fs.Directory.delete_open", side_effect=PermissionError):
            result = self.api("DELETE", LOCAL + "outbox/" + item["share_id"])
        self.assertEqual(result, {"ok": True, "file_removed": False})
        self.assertEqual(path.read_bytes(), b"original")
        self.assertEqual(self.api("GET", LOCAL + "outbox"), {"items": []})
        self.api("GET", LOCAL + "download/" + item["share_id"], status=404)

    def test_filesystem_policy_and_delete_allowlists(self):
        self.start_hub(embedded=True)
        url = LOCAL + "outbox/share"
        for name in ("private.pem", ".env.local", "nodes.json", "secrets.db", "index.json"):
            self.api("POST", url, dict(source="outbox", name=name), 403)
        with directory_link(self.root / "outbox" / "alias", self.root / "drop"):
            self.api("POST", url, dict(source="outbox", name="alias"), 403)
        app, client = self.peer()
        sid = "a" * 32
        with patch.object(self.hub.extensions, "dispatch") as hub_ext, patch.object(app, "extensions") as node_ext:
            for path in ("/api/ext/test/rm", "/api/nodes/peer/ext/test/rm", "/api/health", "/api/mesh/state",
                         CLIPS, CLIPS + "/" + sid + "?force=1", LOCAL + "outbox/share",
                         REMOTE + "outbox/" + sid + "?unexpected=1", LOCAL + "download/" + sid):
                self.api("DELETE", path, status=405)
            for path in ("/ext/test/rm", "/health", "/status", "/events", "/drop/recent", "/mesh/revoke",
                         "/drop/clips/" + sid, "/drop/outbox/" + sid + "?force=1", "/agents/codex/worktrees"):
                self.assertEqual(client.request("DELETE", PREFIX + path, {}, None)[0], 405)
            hub_ext.assert_not_called()
            node_ext.dispatch.assert_not_called()
        self.api("DELETE", REMOTE + "outbox/" + sid, status=404)
        target = PREFIX + "/drop/outbox/" + sid
        self.assertEqual(request(client.peer["port"], "DELETE", target, auth=False)[0], 401)
        spec = {"source": "drop", "name": "received.txt"}
        (app.drop_dir / spec["name"]).write_bytes(b"on peer")
        self.api("POST", REMOTE + "outbox/share", spec, 403)
        self.assertEqual(client.request("POST", PREFIX + "/drop/outbox/share", {},
                                        json.dumps(spec).encode())[0], 403)

    def test_signed_128_mib_stream_range_and_revoke(self):
        self.start_hub()
        app, _ = self.peer()
        path = app.data_dir / "outbox" / "large.bin"
        block = os.urandom(64 << 10)
        expected = hashlib.sha256()
        with path.open("wb") as stream:
            for _ in range(2048):
                stream.write(block)
                expected.update(block)
        item = self.api("POST", REMOTE + "outbox/share", {"source": "outbox", "name": path.name}, 201)
        self.assertEqual(self.api("GET", REMOTE + "outbox")["items"], [item])
        sid = item["share_id"]
        url = REMOTE + "download/" + sid
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        self.addCleanup(conn.close)
        actual = hashlib.sha256()
        with patch("hyperade_hub_gateway.remote._bounded", side_effect=AssertionError("buffered download")):
            tracemalloc.start()
            try:
                conn.request("GET", url, headers={HEADER_TOKEN: TOKEN})
                with conn.getresponse() as response:
                    self.assertEqual((response.status, response.length), (200, 128 << 20))
                    while data := response.read(64 << 10):
                        actual.update(data)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        self.assertEqual(actual.digest(), expected.digest())
        self.assertLess(peak, 16 << 20)
        start, end = 65531, 3 * len(block) + 123
        status, headers, data = request(self.port, "GET", url, headers={"Range": f"bytes={start}-{end}"})
        self.assertEqual(status, 206)
        self.assertEqual(headers["Content-Range"], f"bytes {start}-{end}/{128 << 20}")
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertEqual(headers["Content-Disposition"], "attachment; filename*=UTF-8''large.bin")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Cache-Control"], "private, no-store")
        self.assertEqual(hashlib.sha256(data).digest(), hashlib.sha256((block * 4)[start:end+1]).digest())
        status, headers, data = request(self.port, "GET", url, headers={"Range": "bytes=0-5,9-10"})
        self.assertEqual((status, headers["Content-Range"], data), (416, f"bytes */{128 << 20}", b""))
        self.assertTrue(self.api("DELETE", REMOTE + "outbox/" + sid)["file_removed"])
        self.assertFalse(path.exists())
        self.api("GET", url, status=404)

    def test_chunk_timeout_is_separate_from_control_socket(self):
        self.start_hub()
        _, client = self.peer()
        obj = self.api("POST", REMOTE + "init", {"name": "test.txt", "size": 3}, 201)
        headers = {HEADER_SESSION: obj["session_id"], HEADER_OFFSET: "0", "Content-Type": "application/octet-stream"}
        with patch.object(client, "_exchange", wraps=client._exchange) as exchange:
            self.api("POST", REMOTE + "chunk", b"abc", headers=headers)
            self.assertEqual(exchange.call_args.kwargs, {"timeout": 90, "pool": False})
        self.assertEqual(client.timeout, 25)
        self.api("POST", REMOTE + "finish", {"session_id": obj["session_id"]}, 201)

    def test_clips_limit_replay_ring_ttl_and_demo_isolation(self):
        self.start_hub()
        self.api("GET", CLIPS, status=401, auth=False)
        text = "🔒" * 16384
        self.api("POST", CLIPS, {"text": text + "a"}, 413)
        self.api("POST", CLIPS, {"text": "x", "target_node": "../invalid"}, 400)
        self.api("POST", CLIPS, {"text": ""}, 400)
        cursor = self.hub.log.cursor()
        clip = self.api("POST", CLIPS, {"text": text, "target_node": "local"}, 201)
        self.assertEqual(clip["expires_at"] - clip["created_at"], 86400)
        self.assertEqual(self.api("GET", CLIPS), {"items": [clip]})
        event, = read_events(self.port, f"/api/events?since={cursor}", 1)
        self.assertEqual((event["type"], event["payload"]["id"]), ("drop.clip_added", clip["id"]))
        self.assertNotIn("thread_id", event)
        self.assertNotIn("text", event["payload"])
        self.assertNotIn(text, json.dumps(event, ensure_ascii=False))
        self.hub.toggle_demo(True)
        self.api("GET", CLIPS, status=403)
        self.api("POST", CLIPS, {"text": "demo"}, 403)
        self.api("DELETE", CLIPS + "/" + clip["id"], status=403)
        self.api("GET", LOCAL + "outbox", status=403)
        self.hub.toggle_demo(False)
        self.assertEqual(self.api("GET", CLIPS), {"items": [clip]})
        for i in range(10):
            self.api("POST", CLIPS, {"text": str(i)}, 201)
        items = self.api("GET", CLIPS)["items"]
        self.assertEqual([row["text"] for row in items], list(map(str, reversed(range(10)))))
        cursor = self.hub.log.cursor()
        self.api("DELETE", CLIPS + "/" + clip["id"], status=404)
        self.api("DELETE", CLIPS + "/" + items[0]["id"])
        deleted, = read_events(self.port, f"/api/events?since={cursor}", 1)
        self.assertEqual((deleted["type"], deleted["node_id"]), ("drop.clip_added", "hub"))
        self.assertEqual(deleted["payload"], {"id": items[0]["id"], "deleted": True})
        self.assertEqual(self.api("GET", CLIPS)["items"], items[1:])
        with patch("hyperade_hub_gateway.gateway.time", return_value=items[0]["expires_at"]):
            self.assertEqual(self.api("GET", CLIPS), {"items": []})


if __name__ == "__main__":
    unittest.main()
