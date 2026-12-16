import hashlib
import io
import os
import re
import sys
import tempfile
import unittest
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from dataclasses import asdict
from http.client import HTTPConnection
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic, sleep
from unittest.mock import Mock, patch

# The repository suite runner predates the node identity's loopback-auth dependency.
sys.path.append(str(Path(__file__).resolve().parents[2] / "loopback-auth"))

from hyperade_adapter_base import CAPABILITY_KEYS, AdapterError, EventHub, TurnRequest
from hyperade_artifact_sandbox import HTML_CSP, verify_proxy_headers
from hyperade_drop import HEADER_OFFSET, HEADER_SESSION, DropError
from hyperade_loopback_auth.fs import read_private
from hyperade_mesh_auth import (
    ClientHandshake,
    ServerHello,
    SessionStore,
    format_public_key,
    generate_keypair,
    parse_public_key,
    sign_request,
    sign_session_request,
)
from hyperade_node_agent import NodeApp, NodeServer, PluginRegistry
from hyperade_node_agent.app import MAX_EVENT_FRAME, MAX_THREAD_DETAIL
from hyperade_protocol import DEFAULT_ALLOWED_CIDRS, decode_json, encode_json

BASE = "/node/v1"


class DummyAdapter:
    id, display_name = "codex", "Dummy"
    capabilities = dict.fromkeys(CAPABILITY_KEYS, True)

    def __init__(self, artifact, adapter_id="codex"):
        self.id, self.artifact = adapter_id, artifact
        self.health_calls, self.calls, self.threads = 0, [], {}
        self.hub = EventHub("adapter-local", self.id)

    def health(self):
        self.health_calls += 1
        return {"online": True, "adapter_id": self.id, "internal": "not public"}

    def list_workspaces(self):
        return [{"id": "ws", "name": "Fixture"}]

    def list_threads(self, *, cursor=None, limit=40):
        self.calls.append((cursor, limit))
        return {"threads": list(self.threads.values()), "next_cursor": None, "has_more": False}

    def get_thread(self, thread_id):
        if thread_id not in self.threads:
            raise AdapterError(404, "not_found", "No thread")
        return {"id": thread_id, "messages": [
            {"role": "assistant", "text": f"[Report]({self.artifact.as_uri()})"},
        ]}

    def start_turn(self, req):
        assert isinstance(req, TurnRequest)
        self.calls.append(req)
        tid = req.thread_id or "thread/one"
        self.threads[tid] = {"id": tid}
        self.hub.publish("turn.started", {}, thread_id=tid)
        return {"status": "started", "thread_id": tid}

    def steer_or_stop(self, thread_id, action, text=""):
        self.calls.append((thread_id, action, text))
        return {"ok": True}

    def answer_approval(self, thread_id, request_id, decision):
        self.calls.append((thread_id, request_id, decision))

    def stream_events(self, *, since_seq=0):
        return self.hub.stream(since_seq)

    def close(self):
        self.hub.close()


class NodeAgentTest(unittest.TestCase):
    def test_thread_detail_bounds_encoded_history_without_mutating_adapter(self):
        app = NodeApp.__new__(NodeApp)
        app._turn_lock, app._turns = Lock(), {}
        app._adapter = Mock(return_value=self.adapter)
        app.artifacts = Mock()
        app.artifacts.project_thread.side_effect = lambda detail: detail
        text = '甲"\n' * 300_000
        newest = {"role": "assistant", "text": "最新"}
        messages = [{"role": "user", "text": text}, {"role": "assistant", "text": text},
                    {"role": "user", "text": text}, newest]
        detail = {"id": "thread", "title": "History", "messages": messages}
        with patch.object(self.adapter, "get_thread", return_value=detail):
            result = app.get_thread("codex", "thread")
        self.assertLessEqual(len(encode_json(result)), MAX_THREAD_DETAIL)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["messages"], messages[-2:])
        self.assertEqual(result["turn_seq"], 0)
        self.assertEqual(len(detail["messages"]), 4)
        oversized = {"role": "assistant", "text": "甲" * (2 << 20) + "末尾"}
        with patch.object(self.adapter, "get_thread", return_value=dict(detail, messages=[oversized])):
            result = app.get_thread("codex", "thread")
        self.assertLessEqual(len(encode_json(result)), MAX_THREAD_DETAIL)
        self.assertTrue(result["truncated"])
        self.assertTrue(result["messages"][0]["text"].endswith("末尾"))
        self.assertEqual(len(oversized["text"]), (2 << 20) + 2)

    def setUp(self):
        directory = self.enter_temp()
        self.root = directory
        self.drop = directory / "drop" / "incoming"
        self.artifact = directory / "report.html"
        self.artifact.write_bytes(b"<h1>Fixture</h1>")
        self.adapter = DummyAdapter(self.artifact)
        self.seed, self.key = generate_keypair(backend="pure-python")
        self.peer = {"id": "client", "name": "Client", "public_key": format_public_key(self.key),
                     "tailscale_ip": "100.64.0.2", "port": 18090}

    def enter_temp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return Path(temp.name).resolve()

    def start_server(self, **kwargs):
        app = NodeApp("desk", "Desk", data_dir=self.root / "state", drop_dir=self.drop,
                      allowed_roots=[self.root], adapters={self.adapter.id: self.adapter}, **kwargs)
        server = NodeServer(app, port=0)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        self.addCleanup(self.conn.close)
        return app

    def request(self, method, path, body=b"", headers=None):
        self.conn.request(method, path, body if method != "GET" or body else None, headers or {})
        with self.conn.getresponse() as reply:
            return reply.status, reply.getheaders(), reply.read()

    def json(self, method, path, value=None, *, session=None, headers=None):
        body = encode_json(value) if value is not None else b""
        headers = headers or {}
        if session is not None:
            headers = headers | sign_session_request(session, method, path, body)
        status, _, raw = self.request(method, path, body, headers)
        return status, decode_json(raw)

    def pair(self, app):
        challenge = app.issue_pairing_code()
        self.assertRegex(challenge.code, r"^[0-9]{6}$")
        payload = {"code": challenge.code, "peer": self.peer}
        status, response = self.json("POST", BASE + "/pair", payload)
        self.assertEqual(status, 200)
        self.assertEqual(response["local"]["public_key"], app.public_key)
        self.assertEqual(response["peer"], self.peer)
        self.assertEqual(self.json("POST", BASE + "/pair", payload)[0], 403)
        saved = decode_json((app.data_dir / "peers.json").read_bytes())
        self.assertEqual(saved["client"], self.peer)

    def handshake(self, app):
        client = ClientHandshake("client", "desk", self.seed, parse_public_key(app.public_key), SessionStore())
        payload = asdict(client.hello)
        status, response = self.json("POST", BASE + "/handshake", payload)
        self.assertEqual(status, 200)
        session = client.finish(ServerHello(**response))
        self.assertEqual(self.json("POST", BASE + "/handshake", payload)[0], 401)
        return session

    def test_lan_pairing_filters_ingress_and_exposes_capabilities_only_in_status(self):
        app = self.start_server(allowed_cidrs=("127.0.0.0/8", "100.64.0.0/10", "192.168.1.0/24", "0.0.0.0/0", "::/0"))
        self.assertEqual(app.health()["capabilities"],
                         {"compute": False, "agents": True, "drop": True, "telemetry": True})
        self.assertNotIn("capabilities", self.json("GET", BASE + "/health")[1])
        code = app.issue_pairing_code().code
        for ip in ("192.168.2.8", "8.8.8.8", "2001:4860::8"):
            with self.subTest(ip=ip):
                denied = self.json("POST", BASE + "/pair", {"code": code, "peer": dict(self.peer, tailscale_ip=ip)})
                self.assertEqual(denied, (403, {"paired": False, "error": "invalid_peer"}))
        # The legacy IPv4 tailnet policy still permits an IPv6 tailnet descriptor.
        legacy = dict(self.peer, tailscale_ip="fd7a:115c:a1e0::8")
        self.assertEqual(self.json("POST", BASE + "/pair", {"code": code, "peer": legacy})[0], 200)
        self.peer["tailscale_ip"] = "192.168.1.8"
        self.pair(app)
        session = self.handshake(app)
        status, body = self.json("GET", BASE + "/status", session=session)
        self.assertEqual(status, 200)
        self.assertEqual(body["capabilities"], app.health()["capabilities"])

    def test_lan_policy_and_capabilities_with_no_adapters_or_drop(self):
        seed, _ = generate_keypair(backend="pure-python")
        # Isolate platform-specific state I/O; exercise NodeApp's real pairing policy.
        with (patch("hyperade_node_agent.app.is_plain_local", return_value=True),
              patch("hyperade_node_agent.app._private", return_value=True),
              patch("hyperade_node_agent.app._read_state", side_effect=FileNotFoundError),
              patch("hyperade_node_agent.app._write_state") as save):
            app = NodeApp("desk", "Desk", data_dir=self.root / "state", private_seed=seed,
                          adapters={}, allowed_roots=(), drop_enabled=False,
                          allowed_cidrs=("fd12::/64", "0.0.0.0/0", "::/0", "8.8.8.0/24"))
            self.addCleanup(app.close)
            self.assertEqual(app.health()["capabilities"],
                             {"compute": False, "agents": False, "drop": False, "telemetry": True})
            code = app.issue_pairing_code().code
            for ip in ("8.8.8.8", "fd13::2"):
                self.assertFalse(app.redeem_pairing_code(code, dict(self.peer, tailscale_ip=ip))["paired"])
            save.assert_not_called()
            tailnet = app.redeem_pairing_code(code, self.peer)
            self.assertEqual(tailnet["peer"], self.peer)
            peer = dict(self.peer, tailscale_ip="fd12::2")
            self.assertEqual(app.redeem_pairing_code(app.issue_pairing_code().code, peer)["peer"], peer)
            self.assertEqual(decode_json(save.call_args.args[1]), {"client": peer})

    def test_sample_extension_requires_session_and_publishes_only_in_status(self):
        sample = Path(__file__).resolve().parents[3] / "examples/sample-extension"
        app = self.start_server(ext_dirs=(sample,))
        path = BASE + "/ext/hello-warroom/info"
        self.assertEqual(self.json("GET", path)[0], 401)
        self.pair(app)
        self.assertEqual(self.json("GET", path, headers=sign_request("client", self.seed, "GET", path))[0], 401)
        session = self.handshake(app)
        status, info = self.json("GET", path, session=session)
        self.assertEqual((status, info["node_id"], info["extension"]), (200, "desk", "hello-warroom"))
        for suffix in ("/../info", "/%2e%2e/info", "/%2finfo"):
            self.assertEqual(self.request("GET", BASE + "/ext/hello-warroom" + suffix)[0], 400)
        self.assertEqual(self.request("POST", path, headers={"Content-Length": str((1 << 20) + 1)})[0], 413)
        deadline = monotonic() + 3
        while monotonic() < deadline:
            status, health = self.json("GET", BASE + "/status", session=session)
            if health["extensions"]:
                break
            sleep(.01)
        self.assertEqual((status, health["extensions"]["hello-warroom"]["status"]), (200, "sample"))
        self.assertTrue(health["drop_enabled"])
        self.assertIn("codex", health["adapters"])
        with patch.object(app.extensions, "snapshot", side_effect=AssertionError("public read of telemetry")):
            self.assertEqual(self.json("GET", BASE + "/health"), (200, {
                "ok": True, "node_id": "desk", "name": "Desk", "version": "0.4.0", "protocol_version": 1}))
        self.assertTrue((app.data_dir / "ext" / "hello-warroom").is_dir())

    def test_status_requires_fresh_session_mac_not_legacy_diagnostic_signature(self):
        app = self.start_server(drop_enabled=False)
        path = BASE + "/status"
        self.assertEqual(self.json("GET", path)[0], 401)
        self.pair(app)
        self.assertEqual(self.json("GET", path, headers=sign_request("client", self.seed, "GET", path))[0], 401)
        signed = sign_session_request(self.handshake(app), "GET", path)
        status, snapshot = self.json("GET", path, headers=signed)
        self.assertEqual((status, snapshot["version"], snapshot["protocol_version"]), (200, "0.4.0", 1))
        self.assertEqual(snapshot["public_key"], app.public_key)
        self.assertIs(snapshot["drop_enabled"], False)
        self.assertEqual(snapshot["extensions"], {})
        self.assertEqual(snapshot["icon"], "chip")
        self.assertEqual(snapshot["adapters"]["codex"], {
            "id": "codex", "display_name": "Dummy", "online": True, "capabilities": self.adapter.capabilities})
        self.assertEqual(self.json("GET", path, headers=signed)[0], 401)

    def test_cli_receive_and_artifact_roots_default_and_override(self):
        from hyperade_node_agent.__main__ import main

        for custom in (False, True):
            data = self.root / ("custom" if custom else "default")
            argv = ["node", "--data-dir", str(data)]
            if custom:
                argv += ["--drop-dir", str(self.drop), "--artifact-root", str(data / "first"),
                         "--artifact-root", str(data / "second")]
            with self.subTest(custom=custom), patch.object(sys, "argv", argv), \
                    patch("hyperade_node_agent.__main__.NodeServer") as server, \
                    patch.object(NodeApp, "discover_adapters"):
                main()
                app = server.call_args.args[0]
                self.addCleanup(app.close)
                self.assertEqual(app.drop_dir, self.drop if custom else data / "drop")
                self.assertTrue(app.drop_dir.is_dir())
                self.assertEqual(app.artifacts.allowed_roots, (data / "first", data / "second") if custom
                                 else (data / "artifacts",))
        disabled = NodeApp(data_dir=self.root / "empty", adapters={}, allowed_roots=())
        self.addCleanup(disabled.close)
        self.assertEqual(disabled.artifacts.allowed_roots, ())

    def test_cli_allow_cidr_adds_to_defaults_and_keeps_explicit_bind(self):
        from hyperade_node_agent.__main__ import main

        for extra in ((), ("192.168.1.0/24", "fd12::/64")):
            args = ["node", "--host", "192.168.1.25"]
            for cidr in extra:
                args += ["--allow-cidr", cidr]
            with (self.subTest(extra=extra), patch.object(sys, "argv", args),
                  patch("hyperade_node_agent.__main__.NodeApp") as app,
                  patch("hyperade_node_agent.__main__.NodeServer") as server):
                main()
                self.assertEqual(app.call_args.kwargs["allowed_cidrs"], (*DEFAULT_ALLOWED_CIDRS, *extra))
                server.assert_called_once_with(app.return_value, "192.168.1.25", 18090)

    def test_cli_allow_cidr_rejects_unrestricted_or_invalid_prefix_before_startup(self):
        from hyperade_node_agent.__main__ import main

        for bad in ("0.0.0.0/0", "::/0", "192.168.1.1/24", "192.168.1.0/33", "192.168.1.1",
                    "192.168.1.0/255.255.255.0", "fd12::1%eth0/128", "bad"):
            with (self.subTest(cidr=bad), patch.object(sys, "argv", ["node", "--allow-cidr", bad]),
                  patch("hyperade_node_agent.__main__.NodeApp") as app, redirect_stderr(io.StringIO()) as stderr,
                  self.assertRaises(SystemExit) as exit_error):
                main()
            app.assert_not_called()
            self.assertEqual(exit_error.exception.code, 2)
            self.assertIn("--allow-cidr", stderr.getvalue())

    def test_loopback_lifecycle_and_replay(self):
        app = self.start_server()
        status, health = self.json("GET", BASE + "/health")
        self.assertEqual(set(health), {"ok", "node_id", "name", "protocol_version", "version"})
        first_socket = self.conn.sock
        self.assertEqual((status, health["node_id"]), (200, "desk"))
        self.assertEqual(self.json("GET", BASE + "/health"), (200, health))
        self.assertIs(self.conn.sock, first_socket)
        self.assertEqual(self.adapter.health_calls, 1)
        self.assertEqual(self.json("GET", BASE + "/health?bad")[0], 400)
        agents = BASE + "/agents/codex"
        workspaces = agents + "/workspaces"
        self.assertEqual(self.json("GET", workspaces)[0], 401)
        self.assertEqual(self.json("GET", agents + "/health")[0], 401)
        unpaired = ClientHandshake("client", "desk", self.seed, parse_public_key(app.public_key), SessionStore())
        self.assertEqual(self.json("POST", BASE + "/handshake", asdict(unpaired.hello))[0], 401)
        self.pair(app)
        session = self.handshake(app)
        self.assertEqual(self.json("GET", agents + "/health", session=session),
                         (200, {"online": True, "adapter_id": "codex", "internal": "not public"}))
        self.assertEqual(self.json("GET", BASE + "/agents/missing/health", session=session)[0], 404)
        diagnostics = agents + "/health"
        legacy = sign_request("client", self.seed, "GET", diagnostics)
        self.assertEqual(self.json("GET", diagnostics, headers=legacy)[0], 200)
        self.assertEqual(self.json("GET", workspaces, headers=sign_request("client", self.seed, "GET", workspaces))[0], 401)
        signed = sign_session_request(session, "GET", workspaces)
        self.assertEqual(self.json("GET", workspaces, headers=signed), (200, self.adapter.list_workspaces()))
        fresh_legacy = sign_request("client", self.seed, "GET", diagnostics)
        self.assertEqual(self.json("GET", diagnostics, headers=signed | fresh_legacy)[0], 401)
        self.assertEqual(self.json("GET", diagnostics, headers=fresh_legacy)[0], 200)
        write = agents + "/turns"
        body = encode_json({"prompt": "legacy"})
        status, headers, _ = self.request("POST", write, body, sign_request("client", self.seed, "POST", write, body))
        self.assertEqual((status, dict(headers).get("X-HyperADE-Auth-Failed")), (401, "1"))
        self.assertEqual(self.adapter.calls, [])
        self.assertEqual(self.json("POST", agents + "/turns", {"prompt": " hello ", "request_id": "r"},
                                   session=session), (200, {"status": "started", "thread_id": "thread/one", "turn_seq": 1}))
        self.assertEqual(self.adapter.calls[-1], TurnRequest(prompt=" hello ", request_id="r"))
        status, page = self.json("GET", agents + "/threads?cursor=a%2Bb&limit=4", session=session)
        self.assertEqual((status, page["threads"], self.adapter.calls[-1]), (200, [{"id": "thread/one"}], ("a+b", 4)))
        thread = agents + "/threads/thread%2Fone"
        status, detail = self.json("GET", thread, session=session)
        self.assertEqual(status, 200)
        self.assertEqual(detail["turn_seq"], 1)
        text = detail["messages"][0]["text"]
        self.assertNotIn(self.artifact.as_uri(), text)
        cap = re.fullmatch(r"\[Report\]\(/api/nodes/desk/artifacts/html/(desk_[0-9a-f]{32})\)", text)[1]
        for action, payload, expected in (
            ("steer", {"text": "note"}, ("thread/one", "steer", "note")),
            ("stop", None, ("thread/one", "stop", "")),
            ("approve", {"request_id": "approval", "decision": "accept"}, ("thread/one", "approval", "accept")),
            ("approve", {"request_id": "approval", "decision": {"answers": {"a": "b"}}},
             ("thread/one", "approval", {"answers": {"a": "b"}})),
        ):
            self.assertEqual(self.json("POST", thread + "/" + action, payload, session=session), (200, {"ok": True}))
            self.assertEqual(self.adapter.calls[-1], expected)
        approval = thread + "/approve"
        self.assertEqual(self.json("POST", approval, {"request_id": "approval", "decision": []}, session=session)[0], 400)
        raw = encode_json({"request_id": "approval", "decision": "accept"})
        with patch.object(self.adapter, "answer_approval", side_effect=AdapterError(401, "auth_required", "Adapter login")):
            status, headers, _ = self.request("POST", approval, raw, sign_session_request(session, "POST", approval, raw))
            self.assertEqual(status, 401)
            self.assertNotIn("X-HyperADE-Auth-Failed", dict(headers))
        path = BASE + "/artifacts/html/" + cap
        status, headers, data = self.request("GET", path, headers=sign_session_request(session, "GET", path))
        self.assertEqual((status, data), (200, self.artifact.read_bytes()))
        self.assertEqual(dict(headers)["Content-Security-Policy"], HTML_CSP)
        self.assertTrue(verify_proxy_headers("html", headers))
        path, body = BASE + "/media", b"image bytes"
        headers = sign_session_request(session, "POST", path, body)
        headers.update({"Content-Type": "application/octet-stream", "X-HyperADE-Media-Name": "../picture.png"})
        status, _, raw = self.request("POST", path, body, headers)
        receipt = decode_json(raw)
        self.assertEqual((status, receipt["name"], receipt["size"]), (201, "picture.png", len(body)))
        self.assertEqual((app.data_dir / "media" / receipt["media_id"] / receipt["name"]).read_bytes(), body)
        path = BASE + "/events?since=0"
        self.conn.request("GET", path, headers=sign_session_request(session, "GET", path))
        with self.conn.getresponse() as response:
            self.assertEqual((response.status, response.getheader("Content-Type")), (200, "text/event-stream"))
            self.assertEqual(response.getheader("Transfer-Encoding"), "chunked")
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertEqual(response.getheader("X-Accel-Buffering"), "no")
            self.assertEqual(response.readline(), b"id: 1\n")
            event = decode_json(response.readline()[6:])
            self.assertEqual((event["node_id"], event["type"], event["thread_id"]), ("desk", "turn.started", "thread/one"))
            self.assertEqual(response.readline(), b"\n")
            app.close()
            self.assertEqual(response.read(), b"")

    def test_thread_write_lease_sequence_and_replays(self):
        app = self.start_server()
        self.pair(app)
        session = self.handshake(app)
        base = BASE + "/agents/codex"
        thread = base + "/threads/shared"
        write = {"prompt": "hello", "thread_id": "shared", "request_id": "original", "expected_turn_seq": 0}
        status, first = self.json("POST", base + "/turns", write, session=session)
        self.assertEqual((status, first["turn_seq"]), (200, 1))

        def assert_conflict(result, code):
            status, body = result
            self.assertEqual(status, 409)
            self.assertEqual(body["error"], code)
            self.assertIsInstance(body["message"], str)
            self.assertTrue(body["message"].strip())

        changed = dict(write, request_id="new")
        assert_conflict(self.json("POST", base + "/turns", changed, session=session), "stale_turn_seq")
        for invalid in (-1, True, None, 1.0):
            self.assertEqual(self.json("POST", thread + "/stop", {"expected_turn_seq": invalid}, session=session)[0], 400)
        entered, release = Event(), Event()
        original = self.adapter.steer_or_stop

        def gated(*args):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("Test steer gate timed out")
            return original(*args)

        with patch.object(self.adapter, "steer_or_stop", side_effect=gated), ThreadPoolExecutor(1) as pool:
            current = pool.submit(app.steer_or_stop, "codex", "shared", "steer", "next", expected_turn_seq=1)
            try:
                self.assertTrue(entered.wait(3))
                assert_conflict(self.json("POST", base + "/turns", dict(changed, expected_turn_seq=1),
                                          session=session), "thread_busy")
                assert_conflict(self.json("POST", thread + "/stop", {}, session=session), "thread_busy")
                self.assertEqual(self.json("POST", base + "/turns", write, session=session), (200, first))
                other = dict(changed, thread_id="other")
                self.assertEqual(self.json("POST", base + "/turns", other, session=session)[1]["turn_seq"], 1)
            finally:
                release.set()
            self.assertEqual(current.result(5), {"ok": True})
        self.assertEqual(self.json("GET", thread, session=session)[1]["turn_seq"], 2)
        assert_conflict(self.json("POST", thread + "/stop", {"expected_turn_seq": 1}, session=session),
                        "stale_turn_seq")
        self.assertEqual(self.json("POST", thread + "/stop", {"expected_turn_seq": 2}, session=session)[0], 200)
        self.assertEqual(self.json("GET", thread, session=session)[1]["turn_seq"], 3)

    def test_revoke_evicts_all_peer_sessions_and_allows_new_key(self):
        app = self.start_server()
        self.pair(app)
        one, two = self.handshake(app), self.handshake(app)
        revoke = BASE + "/mesh/revoke"
        self.assertEqual(self.json("POST", revoke, {"peer_id": "other"}, session=one)[0], 403)
        self.assertEqual(self.json("POST", revoke, {"peer_id": "client"})[0], 401)
        code, result = self.json("POST", revoke, {"peer_id": "client"}, session=one)
        self.assertEqual((code, result), (200, {"revoked": True, "peer_id": "client", "revoked_sessions": 2}))
        self.assertEqual(decode_json((app.data_dir / "peers.json").read_bytes()), {})
        for old in (one, two):
            self.assertEqual(self.json("GET", BASE + "/agents/codex/health", session=old)[0], 401)
        rejected = ClientHandshake("client", "desk", self.seed, parse_public_key(app.public_key), SessionStore())
        self.assertEqual(self.json("POST", BASE + "/handshake", asdict(rejected.hello))[0], 401)
        self.seed, key = generate_keypair(backend="pure-python")
        self.peer["public_key"] = format_public_key(key)
        self.pair(app)
        current = self.handshake(app)
        self.assertEqual(self.json("GET", BASE + "/agents/codex/health", session=current)[0], 200)
        self.assertEqual(app.request("POST", revoke, {}, encode_json({"peer_id": "client"}))[0], 200)
        self.assertEqual(self.json("GET", BASE + "/agents/codex/health", session=current)[0], 401)

    def test_streamed_drop_hash_and_offset_binding(self):
        self.assertFalse(self.drop.exists())
        app = self.start_server()
        self.assertTrue(self.drop.is_dir())
        self.pair(app)
        session = self.handshake(app)
        base = BASE + "/drop"
        first, middle, last = b"x" * (128 << 10), b"query", b"done"
        whole = first + middle + last
        status, init = self.json("POST", base + "/init", {"name": "sample.txt", "size": len(whole)}, session=session)
        self.assertEqual(status, 201)
        sid = init["session_id"]

        def upload(offset, body, expected, *, mode="metadata", wrong_offset=False, replay=False):
            digest = hashlib.sha256(expected).hexdigest()
            path = base + "/chunk"
            fields = {"session_id": sid, "offset": offset, "length": len(expected)}
            if mode == "query":
                path += f"?session_id={sid}&offset={offset}&length={len(expected)}"
            if mode in ("query", "unbound"):
                binding = {"content_sha256": digest}
            else:
                binding = {"metadata_sha256": hashlib.sha256(encode_json(dict(fields, content_sha256=digest))).hexdigest()}
            headers = sign_session_request(session, "POST", path, **binding)
            headers.update({HEADER_SESSION: sid, HEADER_OFFSET: str(offset + wrong_offset),
                            "Content-Type": "application/octet-stream", "X-HyperADE-Content-SHA256": digest})
            status, _, raw = self.request("POST", path, body, headers)
            if replay:
                self.assertEqual(self.request("POST", path, body, headers)[0], 401)
            return status, decode_json(raw)

        self.assertEqual(upload(0, first[:-1] + b"z", first)[0], 400)
        self.assertEqual(upload(0, first, first, wrong_offset=True)[0], 401)
        self.assertEqual(upload(0, first, first)[1]["received"], len(first))
        self.assertEqual(upload(len(first), middle, middle, mode="query", wrong_offset=True)[0], 400)
        self.assertEqual(upload(len(first), middle, middle, mode="query")[0], 200)
        offset = len(first) + len(middle)
        status, progress = self.json("POST", base + "/status", {"session_id": sid}, session=session)
        self.assertEqual((status, progress["received"], progress["busy"]), (200, offset, False))
        self.assertEqual(upload(offset, last, last, mode="unbound")[0], 401)
        self.assertEqual(upload(offset, b"nope", last)[0], 400)
        status, reply = upload(offset, last, last, replay=True)
        self.assertEqual((status, reply["received"]), (200, len(whole)))
        payload = {"session_id": sid}
        self.assertEqual(self.json("POST", base + "/finish", payload, session=session)[0], 201)
        self.assertEqual(self.json("POST", base + "/status", payload, session=session)[0], 404)
        self.assertEqual((self.drop / "sample.txt").read_bytes(), whole)
        self.assertEqual(self.json("GET", base + "/recent", session=session)[1]["files"][0]["name"], "sample.txt")
        _, pending = self.json("POST", base + "/init", {"name": "other.txt", "size": 2}, session=session)
        self.assertEqual(self.json("POST", base + "/cancel", {"session_id": pending["session_id"]},
                                   session=session), (200, {"ok": True}))
        self.assertFalse(list(self.drop.glob("*.part")))

    def test_ip_denied_even_with_forwarded_ip(self):
        self.start_server(allowed_cidrs=("100.64.0.0/10",))
        self.assertEqual(self.request("GET", BASE + "/health", headers={"X-Forwarded-For": "100.64.0.2"})[0], 403)

    def test_header_and_body_limits(self):
        self.start_server()
        self.assertEqual(self.request("GET", BASE + "/health", headers={"X-Large": "x" * 17000})[0], 431)
        headers = {"Content-Length": str((25 << 20) + 1), "Content-Type": "application/octet-stream"}
        self.assertEqual(self.request("POST", BASE + "/media", headers=headers)[0], 413)
        self.assertEqual(self.request("POST", BASE + "/drop/chunk", headers={"Transfer-Encoding": "chunked"})[0], 400)

    def test_stable_paired_identity(self):
        kwargs = dict(data_dir=self.root / "state", adapters={}, drop_enabled=False)
        first = NodeApp("desk", "Desk", **kwargs)
        first.redeem_pairing_code(first.issue_pairing_code().code, self.peer)
        first.close()
        second = NodeApp("desk", "Desk", **kwargs)
        self.addCleanup(second.close)
        self.assertEqual(first.public_key, second.public_key)
        self.assertRegex(read_private(first.data_dir / "node.key"), rb"^[0-9a-f]{64}$")
        if os.name != "nt":
            self.assertEqual((first.data_dir / "node.key").stat().st_mode & 0o777, 0o600)
        client = ClientHandshake("client", "desk", self.seed, parse_public_key(second.public_key), SessionStore())
        self.assertIsNotNone(client.finish(ServerHello(**second.accept_handshake(asdict(client.hello)))))

    @unittest.skipIf(os.name == "nt", "The previous Windows node never wrote a binary key")
    def test_upgrade_binary_seed_without_changing_identity(self):
        state = self.root / "legacy"
        state.mkdir(mode=0o700)
        key = state / "node.key"
        key.write_bytes(self.seed)
        key.chmod(0o600)
        app = NodeApp("desk", data_dir=state, adapters={}, drop_enabled=False)
        self.addCleanup(app.close)
        self.assertEqual(app.public_key, self.peer["public_key"])
        self.assertEqual(read_private(key), self.seed.hex().encode("ascii"))

    def test_sse_live_recovery_heartbeat_and_utf8_frame_cap(self):
        app = self.start_server()
        self.pair(app)
        session = self.handshake(app)
        self.assertEqual(self.json("GET", BASE + "/events?since=1", session=session),
                         (409, {"error": "event_cursor_out_of_window"}))
        app.events._events = deque(maxlen=2)

        source = EventHub("desk", "codex")
        for text in ("a", "b", "c", "é" * (MAX_EVENT_FRAME // 2), "after"):
            event = source.publish("turn.delta", {"text": text}, thread_id="fixture")
            app.events.publish("codex", event)
        self.assertEqual(self.json("GET", BASE + "/events?since=0", session=session)[0], 409)
        signed = BASE + "/events?since=3"
        with patch("hyperade_node_agent.server.HEARTBEAT_INTERVAL", 0.01):
            self.conn.request("GET", signed, headers=sign_session_request(session, "GET", signed))
            with self.conn.getresponse() as res:
                self.assertEqual(res.status, 200)
                self.assertEqual(res.readline(), b"id: 4\n")
                self.assertEqual(decode_json(res.readline()[6:])["payload"]["text"], "after")
                self.assertEqual(res.readline(), b"\n")
                self.assertEqual(res.readline(), b"event: heartbeat\n")
                self.assertEqual(decode_json(res.readline()[6:])["seq"], 0)
        self.conn.close()
        signed = BASE + "/events"
        with patch("hyperade_node_agent.server.HEARTBEAT_INTERVAL", 0.01):
            self.conn.request("GET", signed, headers=sign_session_request(session, "GET", signed))
            with self.conn.getresponse() as res:
                self.assertEqual(res.status, 200)
                self.assertEqual(res.readline(), b"event: heartbeat\n")

    def test_media_quotas_include_existing_files_and_serialize_writes(self):
        app = NodeApp("desk", data_dir=self.root / "state", adapters={}, drop_enabled=False)
        self.addCleanup(app.close)
        app.save_media("a.png", b"abcd")
        with patch("hyperade_node_agent.app.MAX_MEDIA_TOTAL", 6):
            with self.assertRaises(DropError):
                app.save_media("b.png", b"efg")
        outcomes = []

        def save():
            try:
                app.save_media("b.png", b"z")
                outcomes.append(201)
            except DropError as exc:
                outcomes.append(exc.status)

        with patch("hyperade_node_agent.app.MAX_MEDIA_FILES", 2):
            workers = [Thread(target=save) for _ in range(6)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
        self.assertEqual(sorted(outcomes), [201] + [413] * 5)

    def test_plugin_and_shared_event_cursor(self):
        plugins = PluginRegistry()
        plugin = object()
        plugins.register("example-hook", plugin)
        self.assertIs(plugins.get("example-hook"), plugin)
        with self.assertRaises(ValueError):
            plugins.register("example-hook", object())
        second = DummyAdapter(self.artifact, "agy-acp")
        app = NodeApp("desk", data_dir=self.root / "state", drop_enabled=False, plugins=plugins,
                      adapters={"codex": self.adapter, "agy-acp": second})
        self.addCleanup(app.close)
        self.assertIs(app.plugins.get("example-hook"), plugin)
        stop = Event()
        stream = app.stream_events(heartbeat_seconds=0.02, stop_event=stop)
        for aid in ("codex", "agy-acp"):
            app.start_turn(aid, {"prompt": "fixture"})
            deadline = monotonic() + 2
            while monotonic() < deadline:
                event = next(stream)
                if event is not None:
                    break
            self.assertIsNotNone(event)
            self.assertEqual((event.seq, event.node_id, event.adapter_id), (1 if aid == "codex" else 2, "desk", aid))
        resumed = app.stream_events(since_seq=1)
        self.assertEqual(next(resumed).seq, 2)
        stop.set()
        with self.assertRaises(StopIteration):
            next(stream)
        app.close()
        with self.assertRaises(StopIteration):
            next(resumed)

    def test_background_discovery_does_not_block_health(self):
        registry = PluginRegistry()
        entered, release, ready = Event(), Event(), Event()

        def delayed(*, node_id):
            self.assertEqual(node_id, "desk")
            entered.set()
            if not release.wait(5):
                raise RuntimeError("Test never released discovery")
            return self.adapter

        second = DummyAdapter(self.artifact, "agy-acp")
        third = DummyAdapter(self.artifact, "claude-code")

        def last(*, node_id):
            ready.set()
            return third

        registry.register("adapter:codex", delayed)
        registry.register("adapter:agy-acp", lambda **_: second)
        registry.register("adapter:claude-code", last)
        app = NodeApp("desk", data_dir=self.root / "state", drop_enabled=False, plugins=registry)
        self.addCleanup(app.close)
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(2))
        self.assertEqual(app.health()["adapters"], {})
        release.set()
        self.assertTrue(ready.wait(2))
        adapters = app.health()["adapters"]
        self.assertIn("codex", adapters)
        self.assertIn("agy-acp", adapters)
        self.assertEqual(self.adapter.health_calls, 1)


if __name__ == "__main__":
    unittest.main()
