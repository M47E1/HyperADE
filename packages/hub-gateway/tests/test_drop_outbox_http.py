"""Real Hub -> paired Node HTTP coverage for the Drop outbox and clips."""

import hashlib
import http.client
import io
import json
import os
import subprocess
import time
import tracemalloc
import unittest
from contextlib import contextmanager
from ipaddress import ip_address
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import quote

from hyperade_artifact_sandbox.policy import sensitive_segment
from hyperade_drop import DropSessionStore
from hyperade_drop.outbox import Outbox
from hyperade_drop.protocol import BUFFER_SIZE
from hyperade_hub_gateway.access import AccessVerifier
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode
from hyperade_hub_gateway.server import GatewayServer, Handler, reply
from hyperade_node_agent import NodeApp
from hyperade_node_agent.server import NodeServer
from hyperade_protocol.listeners import start_listener, stop_listener


class DropHandlerPolicyTests(unittest.TestCase):
    """Exercise the HTTP handler without a listener or Windows filesystem ACLs."""

    def handler(self, method, path, *, borrowed=False, payload=None):
        token = "ab" * 32
        handler = Handler.__new__(Handler)
        handler.command, handler.path = method, path
        handler.server = SimpleNamespace(gateway=Mock(), token=token, borrowed=borrowed)
        handler.headers = http.client.HTTPMessage()
        handler.headers["X-HyperADE-Token"] = token
        if payload is not None:
            body = json.dumps(payload).encode()
            handler.headers["Content-Type"] = "application/json"
            handler.headers["Content-Length"] = str(len(body))
            handler.rfile = io.BytesIO(body)
        handler._ingress = Mock(return_value=ip_address("127.0.0.1"))
        handler._send = Mock()
        return handler

    def test_only_allowlisted_delete_reaches_dispatch(self):
        for path in (
            "/api/ext/anything",
            "/api/nodes/local/ext/example/item",
            "/api/nodes/local/drop/status",
            "/api/nodes/local/drop/outbox/share",
            "/api/drop/clips/" + "a" * 32 + "?extra=1",
        ):
            with self.subTest(path=path):
                handler = self.handler("DELETE", path)
                with patch.object(handler, "_dispatch") as dispatch:
                    handler.do_DELETE()
                dispatch.assert_not_called()
                status, headers, body = handler._send.call_args.args[0]
                self.assertEqual((status, headers["Content-Type"], json.loads(body)),
                                 (404, "application/json", {"error": "not_found"}))
        for prefix in ("/api/drop/clips/", "/api/nodes/local/drop/outbox/"):
            with self.subTest(prefix=prefix):
                handler = self.handler("DELETE", prefix + "a" * 32)
                with patch.object(handler, "_dispatch") as dispatch:
                    handler.do_DELETE()
                dispatch.assert_called_once()

    def test_borrowed_loopback_never_trusted_to_share_from_drop(self):
        for borrowed, expected in ((False, 201), (True, 403)):
            with self.subTest(borrowed=borrowed):
                path = "/api/nodes/local/drop/outbox/share"
                handler = self.handler("POST", path, borrowed=borrowed, payload={"source": "drop", "name": "report.txt"})
                node = Mock()
                node.request.return_value = reply({"ok": True}, 201)
                handler.server.gateway.route_node.return_value = (node, "/node/v1/drop/outbox/share")
                handler.do_POST()
                self.assertEqual(handler._send.call_args.args[0][0], expected)
                self.assertEqual(node.request.call_count, 0 if borrowed else 1)


class HttpDropTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.local = NodeApp("local", data_dir=self.root / "local", adapters={}, embedded=True)
        self.addCleanup(self.local.close)
        discovery = lambda _: {"self": {"tailscale_ip": "127.0.0.1"}, "peers": []}
        self.hub = Gateway(data_dir=self.root / "hub", local_node=EmbeddedNode(self.local), discover=discovery)
        self.addCleanup(self.hub.close)
        self.token = "ab" * 32
        self.primary = self.listen(GatewayServer(("127.0.0.1", 0), self.hub, token=self.token))

    def listen(self, server):
        start_listener(server)
        self.addCleanup(stop_listener, server)
        return server

    @contextmanager
    def response(self, method, path, *, payload=None, headers=None, server=None):
        server = server or self.primary
        fields = {"X-HyperADE-Token": self.token} | (headers or {})
        body = payload
        if payload is not None and not isinstance(payload, bytes):
            body = json.dumps(payload).encode()
            fields["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=12)
        try:
            conn.request(method, path, body=body, headers=fields)
            with conn.getresponse() as response:
                yield response
        finally:
            conn.close()

    def request(self, method, path, **kwargs):
        with self.response(method, path, **kwargs) as response:
            return response.status, response.headers, response.read()

    def share(self, name, *, node="local", source="drop", **extra):
        base = f"/api/nodes/{node}/drop"
        status, _, body = self.request("POST", base + "/outbox/share", payload={"source": source, "name": name} | extra)
        self.assertEqual(status, 201, body)
        return json.loads(body)

    def paired_node(self):
        loopback = ("127.0.0.0/8",)
        for target in ("hyperade_hub_gateway.gateway.TAILNET", "hyperade_hub_gateway.remote.TAILNET",
                       "hyperade_mesh_auth.pairing._TAILNET"):
            patcher = patch(target, loopback)
            patcher.start()
            self.addCleanup(patcher.stop)
        app = NodeApp("remote", data_dir=self.root / "remote", adapters={}, allowed_cidrs=loopback)
        self.addCleanup(app.close)
        server = self.listen(NodeServer(app, port=0))
        status, _, body = self.request("POST", "/api/mesh/pair", payload={
            "tailscale_ip": "127.0.0.1", "port": server.server_port, "code": app.issue_pairing_code().code,
        })
        self.assertEqual(status, 201, body)
        self.hub.remote["remote"].refresh_adapters()
        self.assertTrue(self.hub.remote["remote"].drop_enabled)
        return app, server

    def tunnel(self):
        fixture = json.loads(Path(__file__).with_name("rs256_vectors.json").read_bytes())
        access = AccessVerifier(enabled=True, issuer="https://example.test", aud="aud-1",
                                     owner_email="owner@example.test", fetcher=Mock(return_value={"keys": [fixture["key"]]}),
                                     clock=lambda: 1700000060)
        host = "mobile.example.test"
        server = self.listen(self.primary.tunnel_listener(0, host, access))
        return {"server": server, "headers": {"Host": host, "Cf-Access-Jwt-Assertion": fixture["tokens"]["valid"]}}

    def test_only_grants_download_and_real_access_tunnel_cannot_share_drop(self):
        (self.local.drop_dir / "received.txt").write_bytes(b"private until shared")
        prefix = "/api/nodes/local/drop"
        self.assertEqual(self.request("GET", prefix + "/download/received.txt")[0], 404)
        self.assertEqual(self.request("GET", prefix + "/download/" + "a" * 32)[0], 404)
        share = self.share("received.txt")
        mobile = self.tunnel()
        self.assertEqual(self.request("POST", prefix + "/outbox/share",
                                     payload={"source": "drop", "name": "received.txt"}, **mobile)[0], 403)
        self.assertEqual(self.request("POST", prefix + "/outbox/share", headers={"X-Forwarded-For": "100.64.0.9"},
                                     payload={"source": "drop", "name": "received.txt"})[0], 403)
        self.assertEqual(json.loads(self.request("GET", prefix + "/outbox", **mobile)[2]), {"items": [share]})
        self.assertEqual(self.request("GET", prefix + "/download/" + share["share_id"], **mobile)[2], b"private until shared")
        self.assertEqual(self.request("POST", prefix + "/init", payload={"name": "uploaded.txt", "size": 1}, **mobile)[0], 201)
        owned = self.local.outbox.directory / "owned.txt"
        owned.write_bytes(b"explicit outbox")
        self.assertEqual(self.request("POST", prefix + "/outbox/share",
                                     payload={"source": "outbox", "name": owned.name}, **mobile)[0], 201)

    def test_paths_sensitive_names_hardlinks_symlinks_and_reparse_points_rejected(self):
        drop = self.local.drop_dir
        good = drop / "normal.txt"
        good.write_bytes(b"example")
        hard = drop / "hard.txt"
        os.link(good, hard)
        self.assertEqual(self.request("POST", "/api/nodes/local/drop/outbox/share",
                                     payload={"source": "drop", "name": hard.name})[0], 403)
        hard.unlink()
        folder = self.root / "ordinary"
        folder.mkdir()
        alias = drop / "alias"
        if os.name == "nt":
            cmd = Path(os.environ["SystemRoot"]) / "System32/cmd.exe"
            result = subprocess.run([str(cmd), "/d", "/c", "mklink", "/J", str(alias), str(folder)],
                                    capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
            self.addCleanup(alias.rmdir)
        else:
            alias.symlink_to(folder, target_is_directory=True)
            self.addCleanup(alias.unlink)
        self.assertEqual(self.request("POST", "/api/nodes/local/drop/outbox/share",
                                     payload={"source": "drop", "name": alias.name})[0], 403)
        for name in ("../normal.txt", "nested/normal.txt", "nested\\normal.txt", ".env", "private.pem"):
            with self.subTest(name=name):
                self.assertEqual(self.request("POST", "/api/nodes/local/drop/outbox/share",
                                             payload={"source": "drop", "name": name})[0], 400)

    def test_file_symlink_is_rejected(self):
        target = self.local.drop_dir / "good.txt"
        target.write_bytes(b"data")
        link = target.with_name("symlink.txt")
        try:
            link.symlink_to(target)
        except OSError as exc:
            if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                self.skipTest("File symlink privilege unavailable (junction covered separately)")
            raise
        self.assertEqual(self.request("POST", "/api/nodes/local/drop/outbox/share",
                                      payload={"source": "drop", "name": link.name})[0], 403)

    def test_expiry_persistence_replacement_and_owned_revoke(self):
        prefix = "/api/nodes/local/drop"
        self.local.outbox.clock = lambda: 100
        path = self.local.drop_dir / "received.txt"
        path.write_bytes(b"original")
        expiring = self.share(path.name, ttl_seconds=1)
        self.assertEqual(expiring["expires_at"], 101)
        self.assertEqual(self.request("POST", prefix + "/outbox/share",
                                     payload={"source": "drop", "name": path.name, "ttl_seconds": 604801})[0], 400)
        first = self.share(path.name)
        box = self.local.outbox = Outbox(self.local.outbox.directory, self.local.drop_dir,
                                        sensitive_segment=sensitive_segment, clock=lambda: 101)
        self.assertEqual(box.list(), {"items": [first]})
        path.write_bytes(b"replacement")
        self.assertEqual(self.request("GET", prefix + "/download/" + first["share_id"])[0], 404)
        self.assertEqual(self.request("DELETE", prefix + "/outbox/" + first["share_id"])[0], 200)
        self.assertEqual(path.read_bytes(), b"replacement")
        owned = box.directory / "local.txt"
        owned.write_bytes(b"outbox bytes")
        a, b = (self.share(owned.name, source="outbox") for _ in range(2))
        self.assertEqual(self.request("DELETE", prefix + "/outbox/" + a["share_id"])[0], 200)
        self.assertTrue(owned.exists())
        self.assertEqual(self.request("DELETE", prefix + "/outbox/" + b["share_id"])[0], 200)
        self.assertFalse(owned.exists())

    def test_status_route_reports_resumed_offset(self):
        prefix = "/api/nodes/local/drop"
        sid = json.loads(self.request("POST", prefix + "/init", payload={"name": "continue.bin", "size": 6})[2])["session_id"]
        drop_headers = {"Content-Type": "application/octet-stream", "X-HyperADE-Drop-Session": sid}
        self.assertEqual(self.request("POST", prefix + "/chunk", headers=drop_headers | {"X-HyperADE-Drop-Offset": "0"},
                                      payload=b"abc")[0], 200)
        self.local._drops.close()
        self.local._drops = DropSessionStore(self.local.drop_dir)
        status, _, raw = self.request("POST", prefix + "/status", payload={"session_id": sid})
        self.assertEqual((status, json.loads(raw)["received"]), (200, 3))
        self.assertEqual(self.request("POST", prefix + "/chunk", headers=drop_headers | {"X-HyperADE-Drop-Offset": "3"},
                                      payload=b"def")[0], 200)
        self.assertEqual(self.request("POST", prefix + "/finish", payload={"session_id": sid})[0], 201)
        self.assertEqual(hashlib.sha256((self.local.drop_dir / "continue.bin").read_bytes()).digest(),
                         hashlib.sha256(b"abcdef").digest())

    def test_clip_boundaries_retention_expiry_and_http_event_replay(self):
        clips = "/api/drop/clips"
        cursor = self.hub.log.cursor()
        (self.local.drop_dir / "test.txt").write_bytes(b"outbox")
        share = self.share("test.txt")
        self.assertEqual(self.request("POST", clips, payload={"text": "中" * 21846})[0], 413)
        exact = "中" * 21845 + "!"
        self.assertEqual(self.request("POST", clips, payload={"text": exact, "target_node": "local"})[0], 201)
        with self.response("GET", f"/api/events?since={cursor}") as response:
            self.assertEqual(response.status, 200)
            events = []
            while len(events) < 2:
                line = response.readline()
                self.assertTrue(line)
                if line.startswith(b"data: "):
                    events.append(json.loads(line[6:]))
        self.assertEqual([event["type"] for event in events], ["drop.outbox_updated", "drop.clip_added"])
        self.assertEqual(events[1]["payload"]["target_node"], "local")
        self.assertNotIn("text", events[1]["payload"])
        self.assertEqual(self.request("DELETE", "/api/nodes/local/drop/outbox/" + share["share_id"])[0], 200)
        for number in range(11):
            self.assertEqual(self.request("POST", clips, payload={"text": str(number)})[0], 201)
        items = json.loads(self.request("GET", clips)[2])["items"]
        self.assertEqual([row["text"] for row in items], list(map(str, range(10, 0, -1))))
        path = clips + "/" + items[0]["id"]
        self.assertEqual(self.request("DELETE", path)[0], 200)
        self.assertEqual(self.request("DELETE", path)[0], 404)
        with patch("hyperade_hub_gateway.gateway.time", return_value=time.time() + 86401):
            self.assertEqual(json.loads(self.request("GET", clips)[2]), {"items": []})

    def test_demo_cannot_list_add_or_delete_real_clips(self):
        clips = "/api/drop/clips"
        status, _, raw = self.request("POST", clips, payload={"text": "real clipboard"})
        self.assertEqual(status, 201)
        real_clip = json.loads(raw)
        self.assertEqual(self.request("POST", "/api/demo/toggle", payload={"enabled": True})[0], 200)
        status, _, raw = self.request("GET", clips)
        self.assertEqual((status, json.loads(raw)), (200, {"items": []}))
        self.assertEqual(self.request("POST", clips, payload={"text": "demo clipboard"})[0], 403)
        self.assertEqual(self.request("DELETE", clips + "/" + real_clip["id"])[0], 403)
        self.assertEqual(self.request("POST", "/api/demo/toggle", payload={"enabled": False})[0], 200)
        self.assertEqual(json.loads(self.request("GET", clips)[2]), {"items": [real_clip]})

    def test_remote_ranges_reassemble_and_revoke_over_signed_http(self):
        remote, node_server = self.paired_node()
        name = "测 试.bin"
        data = bytes(range(251)) * 1123
        (remote.drop_dir / name).write_bytes(data)
        row = self.share(name, node="remote")
        base = "/api/nodes/remote/drop"
        prefix = base + "/download/" + row["share_id"]
        self.assertEqual(self.request("GET", "/node/v1/drop/download/" + row["share_id"], server=node_server)[0], 401)
        actual = hashlib.sha256()
        for start, end in ((0, 65535), (65536, 130000), (130001, len(data) - 1)):
            status, headers, raw = self.request("GET", prefix, headers={"Range": f"bytes={start}-{end}"})
            self.assertEqual(status, 206)
            self.assertEqual(headers["Content-Range"], f"bytes {start}-{end}/{len(data)}")
            self.assertEqual(headers["Accept-Ranges"], "bytes")
            self.assertEqual(headers["Content-Disposition"], "attachment; filename*=UTF-8''" + quote(name))
            self.assertEqual(headers["Cache-Control"], "private, no-store")
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            actual.update(raw)
        self.assertEqual(actual.digest(), hashlib.sha256(data).digest())
        self.assertEqual(self.request("GET", prefix, headers={"Range": "bytes=-12"})[2], data[-12:])
        self.assertEqual(self.request("GET", prefix, headers={"Range": f"bytes={len(data)-10}-"})[2], data[-10:])
        for value in ("bytes=0-2,8-9", "bytes=4-2", "bytes=-0", f"bytes={len(data)}-", "other=0-1"):
            status, headers, raw = self.request("GET", prefix, headers={"Range": value})
            self.assertEqual((status, headers["Content-Range"], raw), (416, f"bytes */{len(data)}", b""))
        self.assertEqual(self.request("DELETE", base + "/outbox/" + row["share_id"])[0], 200)
        self.assertEqual(self.request("GET", prefix)[0], 404)
        self.assertTrue((remote.drop_dir / name).exists())

    def test_remote_128_mib_download_constant_memory(self):
        remote, _ = self.paired_node()
        expected = hashlib.sha256()
        count = 128 << 20
        filler = b"x" * (BUFFER_SIZE - 4)
        with (remote.drop_dir / "128mib.bin").open("wb") as stream:
            for number in range(count // BUFFER_SIZE):
                block = number.to_bytes(4, "big") + filler
                stream.write(block)
                expected.update(block)
        key = self.share("128mib.bin", node="remote")["share_id"]
        client = self.hub.remote["remote"]
        actual, transferred = hashlib.sha256(), 0
        tracemalloc.start()
        try:
            baseline = tracemalloc.get_traced_memory()[0]
            tracemalloc.reset_peak()
            with patch.object(client, "_download", wraps=client._download) as proxy:
                with self.response("GET", "/api/nodes/remote/drop/download/" + key) as response:
                    self.assertEqual((response.status, response.length), (200, count))
                    while block := response.read(BUFFER_SIZE):
                        actual.update(block)
                        transferred += len(block)
                proxy.assert_called_once()
            delta = tracemalloc.get_traced_memory()[1] - baseline
        finally:
            tracemalloc.stop()
        print(f"\nDrop v2 128 MiB: tracemalloc peak delta {delta} bytes ({delta / (1 << 20):.3f} MiB)", flush=True)
        self.assertLess(delta, 16 << 20)
        self.assertEqual((transferred, actual.digest()), (count, expected.digest()))


if __name__ == "__main__":
    unittest.main()
