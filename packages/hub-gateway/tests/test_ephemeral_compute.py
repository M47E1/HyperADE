"""Offline HTTP coverage for the isolated worker and owner compute interfaces."""

import base64
import hashlib
import http.client
import ipaddress
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from unittest.mock import Mock, patch

from hyperade_ephemeral_worker import worker_sha256, worker_source_bytes
from hyperade_ephemeral_worker import worker as w
from hyperade_hub_gateway.ephemeral import INVITE, WORKER
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
from hyperade_hub_gateway.server import GatewayServer, Handler
from hyperade_mesh_auth import format_public_key, generate_keypair
from hyperade_node_agent import NodeApp
from hyperade_notify import normalize_agent_event

from test_hub_gateway import TOKEN, running

PUBLIC_HOST = "worker.example.test"
PROBE = {"gpu_name": "Example GPU", "vram_used_mb": 2048, "vram_total_mb": 8192}
STATE = "/api/mesh/state"
POLL = w.API + "poll"
ACCESS = dict(enabled=True, issuer="https://issuer.example.test", aud="fake-aud", owner_email="owner@example.test")


class TestClock:
    now = 1770000000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TunnelWorker(w.Worker):
    """Keep the TCP connection loopback while simulating the edge Host header."""

    def _http(self, method, path, raw, headers, **opts):
        return super()._http(method, path, raw, dict(headers, Host=PUBLIC_HOST), **opts)

    def poll_once(self, *, wait_seconds=1, telemetry=None):
        return super().poll_once(wait_seconds=wait_seconds, telemetry=telemetry)


class ModelHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _send(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Set-Cookie", "unsafe=value")
        self.send_header("X-Upstream", "not public")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.server.calls.append((self.command, self.path, dict(self.headers), b""))
        if self.server.too_large:
            self.send_response(200)
            self.send_header("Content-Length", str(w.RESPONSE_LIMIT + 1))
            self.end_headers()
        else:
            self._send(b'{"object":"list","data":[{"id":"little-model"}]}')

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.calls.append((self.command, self.path, dict(self.headers), raw))
        self._send(b'{"choices":[{"message":{"content":"hello from loopback"}}]}')


class EphemeralComputeTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.dict(os.environ, {"HYPERADE_EPHEMERAL_ENDPOINT": ""}))
        self.clock = TestClock()
        self.hosts = 0

    def hub(self, *, registry=None, local=None, **opts):
        self.hosts += 1
        data = self.root / f"hub-{self.hosts}"
        data.mkdir(mode=0o700)
        config = data / "nodes.json"
        if registry is not None:
            config.write_bytes(registry)
        # Start with a fresh in-memory Hub identity, not a persisted mesh peer fixture.
        with patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError):
            gateway = Gateway(data_dir=data, clock=self.clock, local_node=local or UnavailableNode(), **opts)
        self.stack.callback(gateway.close)
        events = Mock()
        self.stack.enter_context(patch.object(gateway.notify_store, "dispatch_event", events))
        server = self.stack.enter_context(running(GatewayServer(("127.0.0.1", 0), gateway, token=TOKEN)))
        return gateway, server.server_port, events

    def request(self, port, method, path, data=None, headers=None, *, owner=True):
        request_headers = {"Connection": "close"}
        if owner:
            request_headers["X-HyperADE-Token"] = TOKEN
        if data is not None and not isinstance(data, bytes):
            request_headers["Content-Type"] = "application/json"
            data = json.dumps(data, separators=(",", ":")).encode()
        request_headers.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=33)
        try:
            conn.request(method, path, data, request_headers)
            with conn.getresponse() as response:
                return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def invite(self, port, **opts):
        status, headers, raw = self.request(port, "POST", INVITE, opts)
        self.assertEqual(status, 201, raw)
        self.assertEqual(headers["Cache-Control"], "no-store")
        return json.loads(raw)

    def make_worker(self, port, invite, *, openai_port=None, real_drop=False):
        worker = TunnelWorker(
            f"http://127.0.0.1:{port}", invite["invite_token"], invite["hub_node_id"], invite["hub_public_key"],
            openai_port=openai_port or 8000, drop_dir=self.root / ("drop-" + invite["invite_token"][:8]),
            probe=lambda: dict(PROBE), clock=self.clock)
        if openai_port is None:
            worker._local = Mock(return_value=(503, {}, b""))
        if not real_drop:
            # These tests isolate networking from native filesystem permissions.
            worker.drop = Mock()
        self.stack.callback(self.close_worker, worker)
        return worker

    @staticmethod
    def close_worker(worker):
        worker.disconnect()
        if worker.drop is not None:
            worker.drop.close()
            worker.drop = None

    def state(self, port):
        status, _, raw = self.request(port, "GET", STATE)
        self.assertEqual(status, 200, raw)
        return json.loads(raw)

    def node(self, port, node_id):
        return next(node for node in self.state(port)["nodes"] if node["id"] == node_id)

    def run_worker(self, worker):
        self.assertIsNone(worker.poll_once(wait_seconds=0).get("task"))
        thread = Thread(target=worker.run, daemon=True)
        thread.start()

        def stop():
            worker.stop()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive(), "worker did not stop")

        self.stack.callback(stop)
        return stop

    def start_model(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler)
        server.calls = []
        server.too_large = False
        return self.stack.enter_context(running(server))

    @staticmethod
    def notice_types(events, node_id):
        return [call.args[0]["type"] for call in events.call_args_list if call.args[0]["node_id"] == node_id]

    def assert_archived(self, gateway, port, worker, sid, reason):
        state = self.state(port)
        self.assertNotIn(worker.node_id, [row["id"] for row in state["nodes"]])
        summary = next(row for row in state["archived_ephemeral"] if row["id"] == worker.node_id)
        self.assertEqual(set(summary), {"id", "name", "provider", "gpu_name", "joined_at", "archived_at", "reason"})
        self.assertEqual(summary["reason"], reason)
        self.assertIsNone(gateway.ephemeral.store.get(sid))
        self.assertFalse(gateway.config.exists())

    def test_invite_endpoint_precedence_validation_and_demo(self):
        registry = json.dumps(dict(schema=1, hub={"ingress_mode": "cloudflare-access",
                                                  "cloudflare_access": ACCESS}, nodes=[]), indent=2).encode()
        hub, port, _ = self.hub(registry=registry)
        old_stat = hub.config.stat()
        default = self.invite(port)
        self.assertEqual((default["endpoint_mode"], default["endpoint_url"]),
                         ("quick-tunnel-required", "https://<YOUR-TUNNEL-HOST>"))
        self.assertNotIn(ACCESS["issuer"], default["colab_snippet"])
        self.assertEqual(default["quick_tunnel_cmd"], f"cloudflared tunnel --url http://127.0.0.1:{port}")
        self.assertEqual(default["worker_sha256"], worker_sha256())
        for url, mode in (("https://gpu.example.test/", "custom"), ("https://id.trycloudflare.com", "quick-tunnel"),
                          ("http://localhost:9001", "loopback"), ("http://127.0.0.1:9001", "loopback")):
            with self.subTest(url=url):
                result = self.invite(port, endpoint_url=url, session_ttl_seconds=60, warning_before_s=999)
                self.assertEqual((result["endpoint_url"], result["endpoint_mode"], result["warning_before_s"]),
                                 (url.rstrip("/"), mode, 59))
        for value in ("http://public.example.test:9000", "http://localhost", "http://127.0.0.2:90",
                      "https://u:p@example.test", "https://example.test?", "https://example.test#f",
                      "https://example.test\n/x", "https://example.test:99999", "https://example.test/../broken",
                      "javascript:example.test", "", None):
            with self.subTest(value=value):
                self.assertEqual(self.request(port, "POST", INVITE, {"endpoint_url": value})[0], 400)
        for invalid in ({"label": ""}, {"ttl_seconds": True}, {"ttl_seconds": 29},
                        {"session_ttl_seconds": 86401}, {"warning_before_s": 7201},
                        {"capabilities": ["agents"]}, {"surprise": 1}):
            self.assertEqual(self.request(port, "POST", INVITE, invalid)[0], 400)
        self.assertEqual(hub.config.read_bytes(), registry)
        self.assertEqual(hub.config.stat().st_mtime_ns, old_stat.st_mtime_ns)

        with patch.dict(os.environ, {"HYPERADE_EPHEMERAL_ENDPOINT": "https://env.example.test"}):
            _, env_port, _ = self.hub()
            self.assertEqual(self.invite(env_port)["endpoint_mode"], "configured")
            _, arg_port, _ = self.hub(ephemeral_endpoint="https://arg.example.test")
            self.assertEqual(self.invite(arg_port)["endpoint_url"], "https://arg.example.test")
            self.assertEqual(self.invite(arg_port, endpoint_url="https://explicit.example.test")["endpoint_mode"], "custom")
        for url, expected in (("https://q.trycloudflare.com", "quick-tunnel"),
                              ("http://127.0.0.1:1", "loopback"),
                              ("http://invalid.example.test", "quick-tunnel-required")):
            with patch.dict(os.environ, {"HYPERADE_EPHEMERAL_ENDPOINT": url}):
                _, candidate, _ = self.hub()
                self.assertEqual(self.invite(candidate)["endpoint_mode"], expected)
        with self.assertRaises(ValueError):
            self.hub(ephemeral_endpoint="https://example.test/#invalid")
        demo, demo_port, _ = self.hub(demo=True)
        fake = self.invite(demo_port)
        self.assertIs(fake["demo"], True)
        self.assertEqual(demo.ephemeral.invites, {})
        self.assertEqual(self.state(demo_port)["archived_ephemeral"], [])
        self.assertEqual(self.request(demo_port, "GET", WORKER, headers={"X-HyperADE-Invite": fake["invite_token"]})[0], 409)
        for op in ("connect", "poll", "reply", "disconnect"):
            self.assertEqual(self.request(demo_port, "POST", w.API + op, {}, {"Host": PUBLIC_HOST}, owner=False)[0], 409)
        self.assertFalse(demo.config.exists())

    def test_download_throttling_and_colab_hash_before_exec(self):
        hub, port, _ = self.hub()
        invite = self.invite(port, endpoint_url=f"http://127.0.0.1:{port}")
        token = invite["invite_token"]
        external = {"Host": PUBLIC_HOST, "X-HyperADE-Invite": token}
        self.assertEqual(self.request(port, "GET", WORKER)[0], 200)
        status, headers, raw = self.request(port, "GET", WORKER, headers=external, owner=False)
        self.assertEqual((status, raw), (200, worker_source_bytes()))
        for name, expected in (("Content-Type", "text/x-python; charset=utf-8"), ("Cache-Control", "no-store"),
                               ("X-Content-Type-Options", "nosniff"), ("X-HyperADE-Worker-SHA256", worker_sha256())):
            self.assertEqual(headers[name], expected)
        self.assertIn(token, hub.ephemeral.invites)
        for ingress in ({"Origin": f"https://{PUBLIC_HOST}"}, {"Sec-Fetch-Site": "cross-site"}, {"Host": "bad:99999"}):
            self.assertEqual(self.request(port, "GET", WORKER, headers=dict(external, **ingress), owner=False)[0], 403)
        with patch.object(hub, "networks", (ipaddress.ip_network("192.0.2.0/24"),)):
            self.assertEqual(self.request(port, "GET", WORKER, headers=external, owner=False)[0], 403)
        self.assertEqual(self.request(port, "GET", STATE, headers={"Host": PUBLIC_HOST})[0], 403)

        source = invite["colab_snippet"]
        self.assertEqual(len(source.splitlines()), 3)
        fetched = []
        constructor = http.client.HTTPConnection

        def tunnel(*args, **kwargs):
            conn = constructor(*args, **kwargs)
            request = conn.request

            def through_edge(method, path, body=None, headers=None):
                forwarded = dict(headers or {}, Host=PUBLIC_HOST)
                fetched.append((method, path, forwarded))
                return request(method, path, body, forwarded)

            conn.request = through_edge
            return conn

        started = []

        def exec_worker(code, namespace):
            exec(code, namespace)

            def probe_run(worker):
                started.append((worker.hub_id, worker.pinned, worker.invite_token))

            namespace["Worker"].run = probe_run

        with patch.object(http.client, "HTTPConnection", side_effect=tunnel):
            exec(source, {"exec": exec_worker})
            broken = source.replace(invite["worker_sha256"], "0" * 64)
            with self.assertRaisesRegex(RuntimeError, "integrity check"):
                exec(broken, {"exec": Mock(side_effect=AssertionError("executed unverified source"))})
        self.assertEqual(started, [(hub.local_id, hub.public, token)])
        self.assertEqual(fetched, [("GET", WORKER, external)] * 2)

        bad_token = ("f" if token.startswith("0") else "0") * 64
        bad = dict(external, **{"X-HyperADE-Invite": bad_token})
        for _ in range(5):
            self.assertEqual(self.request(port, "GET", WORKER, headers=bad, owner=False)[0], 401)
        self.assertEqual(self.request(port, "GET", WORKER, headers=bad, owner=False)[0], 429)
        self.assertEqual(self.request(port, "GET", WORKER, headers=external, owner=False)[0], 200)
        self.clock.advance(61)
        self.assertEqual(self.request(port, "GET", WORKER, headers=bad, owner=False)[0], 401)
        self.assertFalse(hub.config.exists())

    def test_invite_throttle_isolates_expired_tokens_and_caps_peer_floods(self):
        _, port, _ = self.hub()
        expired, valid = self.invite(port, ttl_seconds=30), self.invite(port)
        self.clock.advance(30)

        def download(token):
            return self.request(port, "GET", WORKER, headers={"Host": PUBLIC_HOST, "X-HyperADE-Invite": token},
                                owner=False)[0]

        for _ in range(5):
            self.assertEqual(download(expired["invite_token"]), 401)
        for _ in range(65):
            self.assertEqual(download(expired["invite_token"]), 429)
        for value in range(5):
            self.assertEqual(download(f"malformed-{value}"), 401)
        self.assertEqual(download("different-malformed"), 429)
        self.assertEqual(download(valid["invite_token"]), 200)
        worker = self.make_worker(port, valid)
        self.assertEqual(worker.connect()["node_id"], worker.node_id)

        self.clock.advance(61)
        for value in range(60):
            self.assertEqual(download(f"{value:08x}" + "0" * 56), 401)
        self.assertEqual(download("f" * 64), 429)
        fresh = self.invite(port)
        self.assertEqual(download(fresh["invite_token"]), 200)
        other = self.make_worker(port, fresh)
        self.assertEqual(other.connect()["node_id"], other.node_id)
        self.assertEqual(download("f" * 64), 429)
        self.clock.advance(61)
        self.assertEqual(download("f" * 64), 401)

    def test_handshake_telemetry_session_and_owner_isolation(self):
        hub, port, events = self.hub()
        model = self.start_model()
        invite = self.invite(port, label="GPU test", session_ttl_seconds=3600, warning_before_s=60)
        headers = {"X-HyperADE-Invite": invite["invite_token"], "Host": PUBLIC_HOST}
        self.assertEqual(self.request(port, "GET", WORKER, headers=headers, owner=False)[2], worker_source_bytes())
        worker = self.make_worker(port, invite, openai_port=model.server_port)
        offer = []
        transport = worker._http

        def capture(method, path, raw, headers, **opts):
            if path == w.API + "connect":
                offer.append(raw)
            return transport(method, path, raw, headers, **opts)

        worker._http = capture
        session = worker.connect()
        self.assertEqual(session["session_id"], worker.sid)
        self.assertEqual(session["warning_before_s"], 60)
        self.assertGreater(session["heartbeat_interval_s"], 0)
        self.assertEqual(self.request(port, "GET", WORKER, headers=headers, owner=False)[0], 401)
        self.assertEqual(self.request(port, "POST", w.API + "connect", offer[0],
                                      {"Host": PUBLIC_HOST, "Content-Type": "application/json"}, owner=False)[0], 401)
        self.assertEqual(worker.poll_once(wait_seconds=0)["task"], None)
        row = self.node(port, worker.node_id)
        self.assertEqual((row["kind"], row["transport"], row["adapters"]), ("ephemeral", "reverse_tunnel", []))
        self.assertTrue(row["online"] and row["drop_enabled"])
        self.assertFalse(row["capabilities"]["agents"])
        self.assertGreaterEqual(row["rtt_ms"], 0)
        self.assertEqual(row["compute"], dict(PROBE, provider="cloud", model_id="little-model",
                                            openai_proxy_ready=True, bound_consumers=[]))
        self.assertEqual(row["ephemeral"]["expires_at"], session["expires_at"])
        self.assertEqual(row["ephemeral"]["session_id"], worker.sid)
        self.assertTrue(row["ephemeral"]["auto_archive"])
        self.assertEqual(self.notice_types(events, worker.node_id), ["node.online"])

        payload = b'{"wait_seconds":0}'
        good = dict(w.mac_headers(worker.sid, worker.key, "POST", POLL, payload, self.clock()),
                    Host=PUBLIC_HOST, **{"Content-Type": "application/json"})
        for update in ({"X-HyperADE-MAC": "hmac-sha256:" + "0" * 64}, {"X-HyperADE-Session-Id": "0" * 32}):
            self.assertEqual(self.request(port, "POST", POLL, payload, dict(good, **update), owner=False)[0], 401)
        self.assertEqual(self.request(port, "POST", POLL, payload, good, owner=False)[0], 200)
        self.assertEqual(self.request(port, "POST", POLL, payload, good, owner=False)[0], 401)
        aliased = dict(good, **w.mac_headers(worker.sid, worker.key, "POST", POLL, payload, self.clock()))
        aliased["X-HyperADE-Nonce"] = aliased["X-HyperADE-Mesh-Nonce"]
        self.assertEqual(self.request(port, "POST", POLL, payload, aliased, owner=False)[0], 400)
        del aliased["X-HyperADE-Mesh-Nonce"]
        self.assertEqual(self.request(port, "POST", POLL, payload, aliased, owner=False)[0], 200)
        nid = worker.node_id
        for method, path in (("GET", STATE), ("GET", f"/api/nodes/{nid}/drop/recent"), ("GET", "/api/theme"),
                             ("GET", "/api/notify/config"), ("GET", f"/api/compute/{nid}/v1/models"),
                             ("POST", INVITE), ("GET", "/api/events"), ("GET", "/")):
            with self.subTest(path=path):
                mac = w.mac_headers(worker.sid, worker.key, method, path, b"", self.clock())
                self.assertIn(self.request(port, method, path, headers=mac, owner=False)[0], (401, 403))
        for suffix in ("agents/codex/health", "ext/example/read", "artifacts/file/example"):
            self.assertEqual(self.request(port, "GET", f"/api/nodes/{nid}/{suffix}")[0], 404)
        self.assertFalse(hub.config.exists())

    def test_expired_invite_and_untrusted_hub_key(self):
        _, port, _ = self.hub()
        expired = self.invite(port, ttl_seconds=30)
        self.clock.advance(30)
        stale = self.make_worker(port, expired)
        with self.assertRaises(w.TunnelRejected) as refusal:
            stale.connect()
        self.assertEqual(refusal.exception.status, 401)
        self.assertEqual(self.request(port, "GET", WORKER, headers={"X-HyperADE-Invite": expired["invite_token"]},
                                      owner=False)[0], 401)
        untrusted = self.invite(port)
        _, pub = generate_keypair(backend="pure-python")
        worker = self.make_worker(port, dict(untrusted, hub_public_key=format_public_key(pub)))
        with self.assertRaisesRegex(ValueError, "Hub identity"):
            worker.connect()
        self.assertIsNone(worker.sid)
        self.assertIsNone(worker.key)

    def test_expiry_offline_recovery_grace_disconnect_and_pending_task(self):
        hub, port, events = self.hub(heartbeat_timeout_s=25, grace_period_s=20)
        worker = self.make_worker(port, self.invite(port, session_ttl_seconds=90, warning_before_s=20))
        worker.connect()
        sid = worker.sid
        worker.poll_once(wait_seconds=0, telemetry=dict(PROBE, provider="cloud", drop_enabled=True))
        self.clock.advance(26)
        hub.ephemeral.tick()
        hub.ephemeral.tick()
        self.assertFalse(self.node(port, worker.node_id)["online"])
        self.assertEqual(self.notice_types(events, worker.node_id), ["node.online", "node.offline"])
        worker.poll_once(wait_seconds=0)
        self.assertTrue(self.node(port, worker.node_id)["online"])
        self.clock.advance(24)
        worker.poll_once(wait_seconds=0)
        self.clock.advance(20)
        hub.ephemeral.tick()
        hub.ephemeral.tick()
        self.assertEqual(self.notice_types(events, worker.node_id),
                         ["node.online", "node.offline", "node.online", "ephemeral.expiring"])
        for call in events.call_args_list:
            raw = call.args[0]
            notice = normalize_agent_event(raw)
            self.assertIn(raw["payload"]["node_name"], notice.title)
            self.assertIn(raw["payload"]["node_name"], notice.body)
            self.assertIn(raw["payload"]["expires_at"], notice.body)
        self.clock.advance(20)
        hub.ephemeral.tick()
        self.assert_archived(hub, port, worker, sid, "expired")
        with self.assertRaises(w.TunnelRejected):
            worker.poll_once(wait_seconds=0)
        graced = self.make_worker(port, self.invite(port))
        graced.connect()
        self.clock.advance(45)
        hub.ephemeral.tick()
        self.assert_archived(hub, port, graced, graced.sid, "heartbeat_timeout")

        disconnected = self.make_worker(port, self.invite(port))
        disconnected.connect()
        sid = disconnected.sid
        disconnected.poll_once(wait_seconds=0, telemetry={"drop_enabled": True})
        with ThreadPoolExecutor(max_workers=1) as pool:
            path = f"/api/nodes/{disconnected.node_id}/drop/recent"
            pending = pool.submit(self.request, port, "GET", path)
            job = disconnected.poll_once(wait_seconds=3)["task"]
            self.assertEqual(job["kind"], "drop_recent")
            disconnected.disconnect()
            self.assertEqual(pending.result(timeout=4)[0], 503)
        self.assert_archived(hub, port, disconnected, sid, "disconnected")
        hub.close()
        self.assertIsNotNone(hub.ephemeral.thread)
        self.assertFalse(hub.ephemeral.thread.is_alive())

    def test_reply_only_resolves_the_exact_worker_session(self):
        _, port, _ = self.hub()
        a = self.make_worker(port, self.invite(port))
        b = self.make_worker(port, self.invite(port))
        a.connect()
        b.connect()
        a.poll_once(wait_seconds=0, telemetry={"drop_enabled": True})
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.request, port, "GET", f"/api/nodes/{a.node_id}/drop/recent")
            task = a.poll_once(wait_seconds=3)["task"]
            self.assertIsNotNone(task)
            result = dict(task_id=task["task_id"], status=200, headers={},
                          body_b64=base64.b64encode(b'{"files":[],"truncated":false}').decode())
            with self.assertRaises(w.TunnelRejected) as wrong:
                b._post("reply", result)
            self.assertEqual(wrong.exception.status, 404)
            self.assertIsNone(b.send_reply(result))
            self.assertFalse(future.done())
            self.assertTrue(a.send_reply(result)["ok"])
            self.assertEqual(future.result(timeout=4)[0], 200)

    def test_long_poll_dispatch_and_reply_refresh_heartbeat(self):
        hub, port, notices = self.hub()
        worker = self.make_worker(port, self.invite(port))
        worker.connect()
        manager = hub.ephemeral
        telemetry = {"openai_proxy_ready": True}

        def start_poll(pool, *, wait_seconds):
            entered = Event()
            observe = manager._observe

            def mark_after_observe(*args):
                observe(*args)
                entered.set()

            with patch.object(manager, "_observe", side_effect=mark_after_observe):
                future = pool.submit(worker.poll_once, wait_seconds=wait_seconds, telemetry=telemetry)
                self.assertTrue(entered.wait(2))
            return future

        with ThreadPoolExecutor(max_workers=2) as pool:
            empty = start_poll(pool, wait_seconds=2)
            self.clock.advance(26)
            manager.tick()
            self.assertTrue(self.node(port, worker.node_id)["online"])
            self.assertIsNone(empty.result(timeout=4)["task"])
            self.assertEqual(manager.get(worker.node_id).last_seen, self.clock())

            polling = start_poll(pool, wait_seconds=3)
            self.clock.advance(10)
            path = f"/api/compute/{worker.node_id}/v1/chat/completions"
            response = pool.submit(self.request, port, "POST", path, {"stream": False})
            task = polling.result(timeout=4)["task"]
            self.assertEqual(task["kind"], "compute_chat")
            self.assertEqual(manager.get(worker.node_id).last_seen, self.clock())
            self.clock.advance(20)
            manager.tick()
            self.assertTrue(self.node(port, worker.node_id)["online"])
            result = dict(task_id=task["task_id"], status=200, headers={"Content-Type": "application/json"},
                          body_b64="e30=")
            self.assertTrue(worker.send_reply(result)["ok"])
            self.assertEqual(response.result(timeout=4)[0], 200)
            self.assertEqual(manager.get(worker.node_id).last_seen, self.clock())
        self.clock.advance(20)
        manager.tick()
        self.assertTrue(self.node(port, worker.node_id)["online"])
        self.assertEqual(self.notice_types(notices, worker.node_id), ["node.online"])

    def test_drop_spool_rewinds_before_forwarding(self):
        _, port, _ = self.hub()
        worker = self.make_worker(port, self.invite(port))
        worker.connect()
        handler = worker.drop.handle
        handler.return_value = w._result(200, {"ok": True})
        self.run_worker(worker)
        data = b"spooled bytes, not an empty chunk"
        digest = hashlib.sha256(data).hexdigest()
        headers = dict(zip(w.DROP_HEADERS, ("b" * 32, "0", digest)),
                       **{"Content-Type": "application/octet-stream"})
        path = f"/api/nodes/{worker.node_id}/drop/chunk"
        wrong_hash = dict(headers, **{w.DROP_HEADERS[2]: "0" * 64})
        self.assertEqual(self.request(port, "POST", path, data, wrong_hash)[0], 400)
        handler.assert_not_called()
        self.assertEqual(self.request(port, "POST", path, data, headers)[0], 200)
        handler.assert_called_once_with("chunk", {name: headers[name] for name in w.DROP_HEADERS}, data)

    def test_queued_requests_keep_their_full_execution_budget(self):
        hub, port, _ = self.hub()
        worker = self.make_worker(port, self.invite(port))
        worker.connect()
        manager = hub.ephemeral
        task_clock = manager.task_clock = TestClock()
        node = manager.get(worker.node_id)
        telemetry = {"openai_proxy_ready": True}
        worker.poll_once(wait_seconds=0, telemetry=telemetry)
        path = f"/api/compute/{worker.node_id}/v1/chat/completions"

        def queue(pool):
            with manager.cv:
                waiting = pool.submit(self.request, port, "POST", path, {"model": "example"})
                self.assertTrue(manager.cv.wait_for(lambda: len(node.queue) == 1, timeout=3))
            return waiting

        def poll():
            return worker.poll_once(wait_seconds=0, telemetry=telemetry)["task"]

        def result(task):
            return dict(task_id=task["task_id"], status=200, headers={"Content-Type": "application/json"},
                        body_b64="e30=")

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = queue(pool)
            a = poll()
            second = queue(pool)
            task_clock.advance(16)
            self.assertTrue(worker.send_reply(result(a))["ok"])
            self.assertEqual(first.result(timeout=3)[0], 200)
            b = poll()
            self.assertEqual(node.inflight.execution_deadline - task_clock(), 28)
            task_clock.advance(16)  # 32 seconds since enqueue, but only 16 seconds in execution.
            self.assertTrue(worker.send_reply(result(b))["ok"])
            self.assertEqual(second.result(timeout=3)[0], 200)

            never_picked_up = queue(pool)
            task_clock.advance(22)
            self.assertIsNone(poll())
            self.assertEqual(never_picked_up.result(timeout=3)[0], 504)
            self.assertFalse(node.queue)

            timed_out = queue(pool)
            late = poll()
            task_clock.advance(28)
            with self.assertRaises(w.TunnelRejected) as rejection:
                worker._post("reply", result(late))
            self.assertEqual(rejection.exception.status, 404)
            self.assertEqual(timed_out.result(timeout=3)[0], 504)

    def test_invite_and_compute_snippet_use_the_actual_listen_address(self):
        hub, port, _ = self.hub()
        worker = self.make_worker(port, self.invite(port))
        worker.connect()
        snippet_path = f"/api/compute/{worker.node_id}/snippet"
        for host, expected, hint in (
            ("", "127.0.0.1", False), ("localhost", "127.0.0.1", False), ("0.0.0.0", "127.0.0.1", False),
            ("127.0.0.1", "127.0.0.1", False), ("::", "[::1]", False), ("::1", "[::1]", False),
            ("192.0.2.42", "192.0.2.42", True), ("2001:db8::42", "[2001:db8::42]", True),
        ):
            with self.subTest(host=host), patch.object(hub, "bound_host", host):
                origin = f"http://{expected}:{port}"
                self.assertEqual(self.invite(port)["quick_tunnel_cmd"], f"cloudflared tunnel --url {origin}")
                code, _, raw = self.request(port, "GET", snippet_path)
                self.assertEqual(code, 200)
                snippet = json.loads(raw)
                self.assertEqual(snippet["base_url"], f"{origin}/api/compute/{worker.node_id}/v1")
                self.assertEqual("bind_hint" in snippet, hint)
                if hint:
                    self.assertIn(origin, snippet["bind_hint"])
                    self.assertIn("loopback", snippet["bind_hint"])

    def test_pairing_cannot_claim_the_id_of_an_active_ephemeral_worker(self):
        hub, port, _ = self.hub()
        worker = self.make_worker(port, self.invite(port))
        worker.connect()
        response = {"id": worker.node_id, "name": "Duplicate"}
        with patch.object(hub, "pair", return_value=response), \
                patch.object(hub, "discover_nodes", return_value={"self": {"tailscale_ip": "100.64.0.1"}}), \
                patch("hyperade_hub_gateway.gateway.current", return_value=hub.seed.hex()):
            status, _, raw = self.request(port, "POST", "/api/mesh/pair",
                                          {"tailscale_ip": "100.64.0.2", "port": 18090, "code": "123456"})
        self.assertEqual((status, json.loads(raw)), (409, {"error": "node_id_already_registered"}))
        self.assertEqual(self.node(port, worker.node_id)["kind"], "ephemeral")
        self.assertFalse(hub.config.exists())

    def test_scoped_token_is_revoked_offline_and_rotated_on_recovery(self):
        hub, port, _ = self.hub()
        worker = self.make_worker(port, self.invite(port, session_ttl_seconds=60))
        worker.connect()
        snippet = f"/api/compute/{worker.node_id}/snippet"
        proxy = f"/api/compute/{worker.node_id}/v1/models"
        token = json.loads(self.request(port, "GET", snippet)[2])["compute_token"]
        self.assertTrue(hub.ephemeral.accepts_compute_token(worker.node_id, token))
        self.clock.advance(26)
        hub.ephemeral.tick()
        self.assertFalse(self.node(port, worker.node_id)["online"])
        bearer = {"Authorization": f"Bearer {token}"}
        self.assertEqual(self.request(port, "GET", proxy, headers=bearer, owner=False)[0], 401)
        self.assertIsNone(json.loads(self.request(port, "GET", snippet)[2])["compute_token"])

        worker.poll_once(wait_seconds=0, telemetry={"openai_proxy_ready": True})
        rotated = json.loads(self.request(port, "GET", snippet)[2])["compute_token"]
        self.assertNotEqual(rotated, token)
        self.assertTrue(hub.ephemeral.accepts_compute_token(worker.node_id, rotated))
        self.assertEqual(self.request(port, "GET", proxy, headers=bearer, owner=False)[0], 401)
        self.clock.advance(34)
        self.assertEqual(self.request(port, "GET", proxy,
                                      headers={"Authorization": f"Bearer {rotated}"}, owner=False)[0], 401)
        self.assertNotIn(rotated, json.dumps(self.state(port)))

    def test_drop_upload_confinement_and_local_handoff(self):
        host = NodeApp(data_dir=self.root / "host-node", adapters={}, private_seed=bytes(32))
        self.stack.callback(host.close)
        hub, port, _ = self.hub(local=EmbeddedNode(host))
        worker = self.make_worker(port, self.invite(port), real_drop=True)
        worker.connect()
        self.run_worker(worker)
        path = f"/api/nodes/{worker.node_id}/drop"
        content = b"file from remote GPU"
        self.assertEqual(self.request(port, "POST", path + "/init", {"name": "../bad.txt", "size": 1})[0], 400)
        status, _, raw = self.request(port, "POST", path + "/init", {"name": "remote.txt", "size": len(content)})
        self.assertEqual(status, 201, raw)
        upload = json.loads(raw)
        self.assertEqual(upload["chunk_size"], w.CHUNK_LIMIT)
        self.assertEqual(upload["node_id"], worker.node_id)
        body = {"session_id": upload["session_id"]}
        headers = dict(zip(w.DROP_HEADERS, (upload["session_id"], "0", "0" * 64)))
        headers["Content-Type"] = "application/octet-stream"
        self.assertEqual(self.request(port, "POST", path + "/chunk", content, headers)[0], 400)
        self.assertEqual(json.loads(self.request(port, "POST", path + "/status", body)[2])["received"], 0)
        for offset, block in ((0, content[:8]), (8, content[8:])):
            headers.update({w.DROP_HEADERS[1]: str(offset), w.DROP_HEADERS[2]: hashlib.sha256(block).hexdigest()})
            self.assertEqual(self.request(port, "POST", path + "/chunk", block, headers)[0], 200)
        self.assertEqual(self.request(port, "POST", path + "/finish", body)[0], 201)
        self.assertEqual((worker.drop_dir / "remote.txt").read_bytes(), content)
        recent = json.loads(self.request(port, "GET", path + "/recent")[2])
        self.assertEqual([row["name"] for row in recent["files"]], ["remote.txt"])
        self.assertEqual(self.request(port, "POST", path + "/read", {"filename": "remote.txt"})[0], 404)
        handoff = dict(source_node_id=worker.node_id, target_node_id=hub.local_id, filename="remote.txt")
        status, _, raw = self.request(port, "POST", "/api/drop/handoff", handoff)
        self.assertEqual(status, 201, raw)
        receipt = json.loads(raw)
        self.assertEqual((receipt["name"], receipt["size"]), ("remote.txt", len(content)))
        self.assertEqual((host.data_dir / "media" / receipt["media_id"] / receipt["name"]).read_bytes(), content)
        self.assertFalse(hub.config.exists())

    def test_compute_allowlist_header_sanitization_bounds_and_bind(self):
        config = json.dumps(dict(schema=1, hub={"ingress_mode": "cloudflare-access",
                                                "cloudflare_access": ACCESS}, nodes=[])).encode()
        hub, port, _ = self.hub(registry=config)
        model = self.start_model()
        worker = self.make_worker(port, self.invite(port), openai_port=model.server_port)
        worker.connect()
        stop = self.run_worker(worker)
        path = f"/api/compute/{worker.node_id}"
        status, headers, raw = self.request(port, "GET", path + "/snippet")
        self.assertEqual(status, 200, raw)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn(TOKEN.encode(), raw)
        snippet = json.loads(raw)
        token = snippet["compute_token"]
        self.assertRegex(token, r"^[0-9a-f]{64}$")
        self.assertIn(f'OPENAI_API_KEY="{token}"', snippet["env_snippet"])
        self.assertIn(f"Authorization: Bearer {token}", snippet["curl_snippet"])
        self.assertEqual(snippet["base_url"], f"http://127.0.0.1:{port}{path}/v1")
        self.assertTrue(snippet["openai_proxy_ready"])
        self.assertNotIn(token, json.dumps(self.state(port)))
        bearer = {"Authorization": f"Bearer {token}"}
        owner_bearer = {"Authorization": f"Bearer {TOKEN}"}
        self.assertEqual(self.request(port, "GET", path + "/v1/models", headers=owner_bearer, owner=False)[0], 401)
        self.assertEqual(self.request(port, "GET", path + "/v1/files", headers=bearer, owner=False)[0], 401)
        chat = {"model": "little-model", "messages": [{"role": "user", "content": "hello"}]}
        status, _, raw = self.request(port, "POST", path + "/v1/chat/completions", dict(chat, stream=True))
        self.assertEqual((status, json.loads(raw)), (400, {"error": "streaming_not_supported"}))
        self.assertFalse(any(call[0] == "POST" for call in model.calls))
        for owner, headers in ((True, {}), (False, bearer)):
            status, response, raw = self.request(port, "GET", path + "/v1/models", headers=headers, owner=owner)
            self.assertEqual(status, 200, raw)
            self.assertEqual(json.loads(raw)["data"][0]["id"], "little-model")
            self.assertNotIn("Set-Cookie", response)
            self.assertNotIn("X-Upstream", response)
            self.assertEqual(response["X-Content-Type-Options"], "nosniff")
            status, _, raw = self.request(port, "POST", path + "/v1/chat/completions", chat, headers, owner=owner)
            self.assertEqual(status, 200, raw)
            self.assertEqual(json.loads(raw)["choices"][0]["message"]["content"], "hello from loopback")
        for method, target, headers, raw in model.calls:
            self.assertNotIn("Authorization", headers)
            self.assertNotIn("X-HyperADE-Token", headers)
            self.assertNotIn("text/event-stream", headers["Accept"])
            self.assertIn((method, target), {("GET", "/v1/models"), ("POST", "/v1/chat/completions")})
            if method == "POST":
                self.assertEqual(json.loads(raw), chat)
        for method, target in (("GET", STATE), ("GET", path + "/snippet"), ("POST", path + "/bind")):
            self.assertEqual(self.request(port, method, target, headers=bearer, owner=False)[0], 401)
        other = self.make_worker(port, self.invite(port), openai_port=model.server_port)
        other.connect()
        other_path = f"/api/compute/{other.node_id}"
        self.assertEqual(self.request(port, "GET", other_path + "/v1/models", headers=bearer, owner=False)[0], 401)
        status, _, ticket = self.request(port, "POST", "/api/browser/ticket")
        self.assertEqual(status, 200)
        status, cookie, _ = self.request(port, "GET", "/?ticket=" + ticket.decode(), owner=False)
        self.assertEqual(status, 302)
        browser = {"Cookie": cookie["Set-Cookie"].split(";")[0]}
        self.assertEqual(self.request(port, "GET", path + "/snippet", headers=browser, owner=False)[0], 200)
        self.assertEqual(self.request(port, "GET", path + "/v1/models", headers=browser, owner=False)[0], 200)
        with patch.object(Handler, "_ingress", return_value=ipaddress.ip_address("192.0.2.1")), \
                patch.object(hub.access, "verify", return_value=True):
            self.assertEqual(self.request(port, "GET", path + "/v1/models", headers=bearer, owner=False)[0], 401)
        self.assertEqual(self.request(port, "GET", path + "/v1/files")[0], 404)
        self.assertEqual(self.request(port, "GET", path + "/v1/%2e%2e/models")[0], 400)

        for action, expected in (("bind", ["local"]), ("unbind", [])):
            status, _, _ = self.request(port, "POST", path + "/bind", {"consumer_node_id": "local", "action": action})
            self.assertEqual(status, 200)
            row = self.node(port, worker.node_id)
            self.assertEqual(row["compute"]["bound_consumers"], expected)
        self.assertEqual(self.request(port, "POST", path + "/bind", {"consumer_node_id": "../", "action": "bind"})[0], 400)
        self.assertEqual(self.request(port, "POST", path + "/v1/chat/completions", b"",
                                      {"Content-Length": str(w.CHAT_LIMIT + 1), "Content-Type": "application/json"})[0], 413)
        self.assertEqual(self.request(port, "POST", path + "/v1/chat/completions", b'{"x":1,"x":2}',
                                      {"Content-Type": "application/json"})[0], 400)
        model.too_large = True
        self.assertEqual(self.request(port, "GET", path + "/v1/models")[0], 502)
        stop()
        self.assertEqual(self.request(port, "GET", path + "/v1/models", headers=bearer, owner=False)[0], 401)
        self.assertNotIn(token, json.dumps(self.state(port)))
        self.assertEqual(hub.config.read_bytes(), config)


if __name__ == "__main__":
    unittest.main()
